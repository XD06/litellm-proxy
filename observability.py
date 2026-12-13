#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import copy
import hashlib
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from history_store import RequestHistoryStore
from pricing_resolver import PricingResolver
from routing_explain import enrich_request
from usage_accounting import (
    _model_lookup_keys,
    add_usage_totals,
    empty_usage,
    has_usage,
    normalize_usage,
    price_usage,
    safe_float,
)


def empty_usage_with_cost() -> Dict[str, Any]:
    out: Dict[str, Any] = empty_usage()
    out["cost_usd"] = 0.0
    return out


def aggregate_attempt_usage(attempts: Any) -> tuple[Dict[str, int], float]:
    usage = empty_usage()
    cost_usd = 0.0
    for attempt in attempts or []:
        if not isinstance(attempt, dict):
            continue
        attempt_usage = normalize_usage(attempt.get("usage") or attempt)
        if not has_usage(attempt_usage):
            continue
        for key in empty_usage():
            usage[key] += attempt_usage[key]
        cost_usd += safe_float(attempt.get("cost_usd"))
    return usage, round(cost_usd, 10)


def aggregate_attempt_pricing(attempts: Any) -> tuple[str, str, Dict[str, Any]]:
    states = []
    sources = []
    snapshots = []
    for attempt in attempts or []:
        if not isinstance(attempt, dict) or not has_usage(attempt.get("usage") or attempt):
            continue
        state = str(attempt.get("cost_status") or "legacy")
        source = str(attempt.get("pricing_source") or "")
        snapshot = attempt.get("pricing_snapshot")
        states.append(state)
        if source and source not in sources:
            sources.append(source)
        if isinstance(snapshot, dict) and snapshot:
            snapshots.append(copy.deepcopy(snapshot))
    if "pending" in states:
        status = "pending"
    elif "unpriced" in states:
        status = "unpriced"
    elif "estimated" in states:
        status = "estimated"
    elif states and all(state == "priced" for state in states):
        status = "priced"
    else:
        status = "legacy"
    snapshot_out = snapshots[0] if len(snapshots) == 1 else ({"attempts": snapshots} if snapshots else {})
    return status, ",".join(sources), snapshot_out


class ProxyObservability:
    def __init__(self, cfg: Dict[str, Any], *, restore_history: bool = True):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._active: Dict[str, Dict[str, Any]] = {}
        self._recent = deque(maxlen=self._recent_limit())
        self._health_probe_events = deque(maxlen=self._health_probe_limit())
        self._counters = self._new_counters()
        self._history = RequestHistoryStore(cfg)
        self._pricing = PricingResolver(
            cfg,
            self._history,
            network_clear_fn=self.background_network_clear,
        )
        # Post-request usage listeners (e.g. client-key quota accounting).
        # Called with the finished recent_item after every record_request_end.
        self._usage_listeners: List[Any] = []
        self._first_event_stats_cache: Dict[tuple, tuple] = {}
        # Cache for failure_summary — invalidated whenever _recent changes.
        self._failure_summary_cache: Optional[Dict[str, Any]] = None
        self._provider_activity_version = 0
        self._probe_version = 0
        self._provider_activity_cache: Dict[tuple, Dict[str, Dict[str, Any]]] = {}
        self._init_o1_caches_locked()
        # Wall-clock time of the most recent request completion (success or
        # failure).  Used by the idle-health-checker to decide how aggressively
        # to probe providers: right after a request finishes we check more
        # often (the user may send another request soon), while after a long
        # idle period we back off to a slow cadence.
        self._last_request_finished_at: float = 0.0
        # Rebuilding counters from SQLite history is only needed at cold start.
        # During a config hot-swap the fresh instance immediately receives the
        # live in-memory counters via migrate_counters_from(), which overwrites
        # whatever a rebuild would produce -- so the full-table aggregate would
        # be pure wasted work on every admin save (and scales with history
        # size). Hot-reload callers pass restore_history=False.
        if restore_history:
            self._restore_counters_from_history()

    def _restore_counters_from_history(self) -> None:
        counters = self._history.rebuild_counters()
        if counters is None:
            return
        recent = self._history.recent_requests(self._recent_limit())
        with self._lock:
            in_flight = int(self._counters.get("requests_in_flight") or 0)
            self._counters = counters
            self._counters["requests_in_flight"] = in_flight
            if recent is not None:
                self._recent = deque(recent, maxlen=self._recent_limit())
            self._health_probe_events = deque(maxlen=self._health_probe_limit())
            self._failure_summary_cache = None  # Invalidate after restore
            self._counters_version += 1
            self._counters_cache = None
            self._durable_probe_cache = None
            self._rebuild_o1_caches_locked()
            self._invalidate_provider_activity_locked()

    def _recent_limit(self) -> int:
        try:
            return int((self.cfg.get("observability") or {}).get("recent_requests_limit", 200))
        except Exception:
            return 200

    def _health_probe_limit(self) -> int:
        try:
            return max(20, min(1000, int((self.cfg.get("observability") or {}).get("health_probe_events_limit", 200))))
        except Exception:
            return 200

    def _new_counters(self) -> Dict[str, Any]:
        return {
            "requests_total": 0,
            "requests_success": 0,
            "requests_failed": 0,
            "requests_in_flight": 0,
            "attempts_total": 0,
            "attempts_success": 0,
            "attempts_failed": 0,
            "by_client_format": {},
            "by_endpoint": {},
            "by_model": {},
            "by_provider": {},
            "by_status": {},
            "by_attempt_http_status": {},
            "by_error_type": {},
            "by_failure_reason": {},
            "usage": empty_usage_with_cost(),
            "by_model_usage": {},
        }

    def migrate_counters_from(self, old_obs: "ProxyObservability") -> None:
        """从旧实例接管内存计数器/最近请求/在途请求/启动时间。

        热加载配置时调用：避免每次改配置都把 provider 统计清零。
        _history（SQLite）在新实例 __init__ 已重新打开，无需迁移。"""
        if old_obs is None:
            return
        with old_obs._lock:
            counters = old_obs._counters
            recent = old_obs._recent
            probe_events = getattr(old_obs, "_health_probe_events", deque(maxlen=self._health_probe_limit()))
            active = dict(old_obs._active)
            started_at = old_obs._started_at
            last_request_finished_at = getattr(old_obs, "_last_request_finished_at", 0.0)
        # Set up forwarding so any in-flight request that calls
        # record_request_end on the OLD observability after the hot-swap
        # still updates _last_request_finished_at on the NEW one.
        old_obs._migrated_to = self
        # Usage listeners (e.g. client-key quota accounting) must survive a
        # config hot-swap, otherwise the newly built instance silently stops
        # accounting keys until the next process restart.
        for _listener in list(getattr(old_obs, "_usage_listeners", None) or []):
            self.add_usage_listener(_listener)
        if hasattr(old_obs, "_history") and old_obs._history:
            try:
                old_obs._history.shutdown()
            except Exception:
                pass
        if hasattr(old_obs, "_pricing") and old_obs._pricing:
            try:
                old_obs._pricing.shutdown()
            except Exception:
                pass
        with self._lock:
            self._counters = counters
            self._recent = recent
            self._health_probe_events = probe_events
            self._active = active
            self._started_at = started_at
            self._last_request_finished_at = last_request_finished_at
            self._counters_version += 1
            self._counters_cache = None
            self._durable_probe_cache = None
            self._rebuild_o1_caches_locked()
            self._invalidate_provider_activity_locked()

    def reset(self) -> None:
        with self._lock:
            self._started_at = time.time()
            self._active.clear()
            self._recent = deque(maxlen=self._recent_limit())
            self._health_probe_events = deque(maxlen=self._health_probe_limit())
            self._counters = self._new_counters()
            self._last_request_finished_at = 0.0
            self._first_event_stats_cache.clear()
            self._failure_summary_cache = None
            self._counters_version += 1
            self._counters_cache = None
            self._durable_probe_cache = None
            self._init_o1_caches_locked()
            self._invalidate_provider_activity_locked()

    def _init_o1_caches_locked(self) -> None:
        if not hasattr(self, "_counters_version"):
            self._counters_version: int = 0
        if not hasattr(self, "_counters_cache_ver"):
            self._counters_cache_ver: int = -1
        if not hasattr(self, "_counters_cache"):
            self._counters_cache: Optional[Dict[str, Any]] = None
        self._recent_seq: int = 0
        self._latest_success_by_provider: Dict[str, Tuple[int, str]] = {}
        self._latest_success_by_key: Dict[Tuple[str, int], Tuple[int, str]] = {}
        self._latest_success_global: Optional[Tuple[int, str]] = None
        self._recent_real_success_ts: Dict[Tuple[str, str], Tuple[int, float]] = {}
        self._first_event_ring: Dict[Tuple[str, str, str], deque] = {}
        self._o1_recent_sig: Tuple[int, Optional[int]] = (
            len(self._recent),
            id(self._recent[0]) if self._recent else None,
        )

    def _sync_o1_caches_locked(self) -> None:
        sig = (len(self._recent), id(self._recent[0]) if self._recent else None)
        if sig != self._o1_recent_sig:
            self._rebuild_o1_caches_locked()
            self._provider_activity_version += 1
            self._counters_version += 1
            self._provider_activity_cache.clear()

    def _rebuild_o1_caches_locked(self) -> None:
        self._init_o1_caches_locked()
        for item in reversed(self._recent):
            self._recent_seq += 1
            self._record_o1_item_locked(item, self._recent_seq)
        self._o1_recent_sig = (
            len(self._recent),
            id(self._recent[0]) if self._recent else None,
        )

    def _record_o1_item_locked(self, item: Dict[str, Any], seq: int) -> None:
        status_code = int(item.get("status_code") or 0)
        request_model = str(item.get("model") or "").strip()
        request_profile = str(item.get("request_profile") or "plain")
        is_real_success = (
            status_code < 400
            and str(item.get("endpoint") or "") != "key_test"
        )
        finished_at = float(item.get("finished_at") or 0)
        attempts = item.get("attempts") or ()

        # _first_event_ring keeps newest requests first, attempts in order.
        ring_len = max(64, self._recent_limit())
        for attempt in reversed(attempts):
            prov = str(attempt.get("provider") or "")
            fe_key = (prov, request_model, request_profile)
            dq = self._first_event_ring.get(fe_key)
            if dq is None:
                if len(self._first_event_ring) >= 1024:
                    oldest_key = next(iter(self._first_event_ring))
                    self._first_event_ring.pop(oldest_key, None)
                dq = deque(maxlen=ring_len)
                self._first_event_ring[fe_key] = dq
            dq.appendleft(
                (
                    seq,
                    str(attempt.get("outcome") or ""),
                    str(attempt.get("error_type") or ""),
                    max(0, int(attempt.get("duration_ms") or 0)),
                    int(attempt.get("first_event_ms") or 0),
                )
            )

        if status_code >= 400:
            return
        for attempt in reversed(attempts):
            if str(attempt.get("outcome") or "") != "success":
                continue
            prov = str(attempt.get("provider") or "")
            if not prov:
                continue
            prov_model = str(attempt.get("provider_model") or "").strip()
            chosen_model = prov_model or request_model
            if chosen_model:
                self._latest_success_by_provider[prov] = (seq, chosen_model)
                if self._latest_success_global is None or self._latest_success_global[0] < seq:
                    self._latest_success_global = (seq, chosen_model)
                try:
                    k_idx = int(attempt.get("key_index"))
                except (TypeError, ValueError):
                    k_idx = -1
                if k_idx >= 0:
                    self._latest_success_by_key[(prov, k_idx)] = (seq, chosen_model)
            if is_real_success:
                self._recent_real_success_ts[(prov, "")] = (seq, finished_at)
                if prov_model:
                    self._recent_real_success_ts[(prov, prov_model)] = (seq, finished_at)
                if request_model and request_model != prov_model:
                    self._recent_real_success_ts[(prov, request_model)] = (seq, finished_at)

    @staticmethod
    def _clone_counters_fast(counters: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "requests_total": counters["requests_total"],
            "requests_success": counters["requests_success"],
            "requests_failed": counters["requests_failed"],
            "requests_in_flight": counters["requests_in_flight"],
            "attempts_total": counters["attempts_total"],
            "attempts_success": counters["attempts_success"],
            "attempts_failed": counters["attempts_failed"],
            "by_client_format": dict(counters["by_client_format"]),
            "by_endpoint": dict(counters["by_endpoint"]),
            "by_model": dict(counters["by_model"]),
            "by_provider": {
                k: {
                    "attempts": v["attempts"],
                    "success": v["success"],
                    "failed": v["failed"],
                    "by_upstream_format": dict(v.get("by_upstream_format") or {}),
                    "usage": dict(v.get("usage") or {}),
                }
                for k, v in counters["by_provider"].items()
            },
            "by_status": dict(counters["by_status"]),
            "by_attempt_http_status": dict(counters["by_attempt_http_status"]),
            "by_error_type": dict(counters["by_error_type"]),
            "by_failure_reason": dict(counters["by_failure_reason"]),
            "usage": dict(counters["usage"]),
            "by_model_usage": {k: dict(v) for k, v in counters["by_model_usage"].items()},
        }

    def _get_derived_counters_locked(self) -> Dict[str, Any]:
        if self._counters_cache is None or self._counters_cache_ver != self._counters_version:
            self._counters_cache = self._with_derived_counters(
                self._clone_counters_fast(self._counters)
            )
            self._counters_cache_ver = self._counters_version
        return dict(self._counters_cache)

    def first_event_latency_stats(
        self,
        provider: str,
        client_model: str,
        request_profile: str,
        *,
        min_samples: int = 20,
    ) -> Dict[str, int]:
        key = (str(provider or ""), str(client_model or ""), str(request_profile or "plain"))
        now = time.monotonic()
        with self._lock:
            cached = self._first_event_stats_cache.get(key)
            if cached and now - float(cached[0]) < 60.0:
                return dict(cached[1])
            self._sync_o1_caches_locked()
            min_seq = self._recent_seq - len(self._recent) + 1
            ring = list(self._first_event_ring.get(key) or ())

        values = []
        recent_timeouts = []
        matching_attempts = 0
        for seq, outcome, error_type, duration_ms, first_event_ms in ring:
            if seq < min_seq:
                break
            if matching_attempts < 20 and error_type == "first_event_timeout":
                recent_timeouts.append(duration_ms)
            matching_attempts += 1
            if outcome == "success" and first_event_ms > 0:
                values.append(first_event_ms)

        stats = None
        if len(values) < max(1, int(min_samples or 20)):
            stats = self._history.first_event_latency_stats(key[0], key[1], key[2])
        if not stats or int(stats.get("count") or 0) < len(values):
            values.sort()
            index = max(0, ((95 * len(values) + 99) // 100) - 1) if values else 0
            stats = {
                "count": len(values),
                "p95_ms": values[index] if values else 0,
                "recent_timeout_count": len(recent_timeouts),
                "timeout_floor_ms": max(recent_timeouts, default=0),
            }

        normalized = {
            "count": max(0, int(stats.get("count") or 0)),
            "p95_ms": max(0, int(stats.get("p95_ms") or 0)),
            "recent_timeout_count": max(
                len(recent_timeouts), max(0, int(stats.get("recent_timeout_count") or 0))
            ),
            "timeout_floor_ms": max(
                max(recent_timeouts, default=0), max(0, int(stats.get("timeout_floor_ms") or 0))
            ),
        }
        with self._lock:
            if len(self._first_event_stats_cache) >= 1024 and key not in self._first_event_stats_cache:
                oldest_key = next(iter(self._first_event_stats_cache))
                self._first_event_stats_cache.pop(oldest_key, None)
            self._first_event_stats_cache[key] = (now, normalized)
        return dict(normalized)

    def last_request_finished_at(self) -> float:
        """Return the wall-clock time of the most recent request completion.

        Returns 0.0 if no request has completed since startup. Used by the
        idle-health-checker to adapt its probe cadence: right after a request
        finishes we check more often (the user may send another soon), while
        after a long idle period we back off.

        The _recent deque is shared by reference across config hot-swaps
        (migrate_counters_from assigns it, not copies it), so it always
        reflects the latest request completions — even when the scalar
        _last_request_finished_at was lost during a multi-hop migration
        chain (B→C→D where B's forwarding only reaches C, not D).
        We therefore use the most recent _recent entry as a fallback.
        """
        with self._lock:
            ts = self._last_request_finished_at
            if ts > 0:
                return ts
            # Fallback: derive from the most recent _recent entry.
            # The deque is shared across migrations, so this always has
            # the latest data even if the scalar was lost.
            if self._recent:
                try:
                    return float(self._recent[0].get("finished_at") or 0)
                except (IndexError, TypeError, ValueError):
                    pass
            return 0.0

    def background_network_clear(self) -> bool:
        """True when background upstream fetches may use the network.

        Background-only tasks (model discovery, AA price resolution) poll this
        before each network call and defer while it returns False, so they
        never compete with live traffic for bandwidth or upstream rate limits.
        The network counts as busy while any real request is in flight and for
        background.quiet_window_s afterwards (burst protection). Urgent,
        user-triggered fetches bypass this check entirely.
        """
        try:
            with self._lock:
                in_flight = int(self._counters.get("requests_in_flight") or 0)
                last = self._last_request_finished_at
                if not last and self._recent:
                    try:
                        last = float(self._recent[0].get("finished_at") or 0)
                    except (IndexError, TypeError, ValueError):
                        last = 0.0
            if in_flight > 0:
                return False
            try:
                quiet = float((self.cfg.get("background") or {}).get("quiet_window_s", 120.0))
            except (TypeError, ValueError):
                quiet = 120.0
            if quiet <= 0:
                return True
            return not (last > 0 and (time.time() - last) < quiet)
        except Exception:
            return True

    def clear_history(self) -> Dict[str, Any]:
        history_result = self._history.clear()
        with self._lock:
            active_count = len(self._active)
            self._started_at = time.time()
            self._recent = deque(maxlen=self._recent_limit())
            self._counters = self._new_counters()
            self._counters["requests_in_flight"] = active_count
            self._counters_version += 1
            self._counters_cache = None
            self._failure_summary_cache = None
            self._init_o1_caches_locked()
            self._invalidate_provider_activity_locked()
        return {
            "memory": {
                "recent_requests_cleared": True,
                "counters_reset": True,
                "active_requests_preserved": active_count,
            },
            "history": history_result,
        }

    def delete_requests(self, request_ids: Any) -> Dict[str, Any]:
        ids = []
        seen = set()
        for value in request_ids or []:
            rid = str(value or "").strip()
            if not rid or rid in seen:
                continue
            seen.add(rid)
            ids.append(rid)
            if len(ids) >= 500:
                break

        history_result = self._history.delete_requests(ids)
        with self._lock:
            before = len(self._recent)
            remaining = [item for item in self._recent if str(item.get("request_id") or "") not in seen]
            self._recent = deque(remaining, maxlen=self._recent_limit())
            recent_deleted = before - len(self._recent)
            self._invalidate_provider_activity_locked()
        return {
            "memory": {
                "requested": len(ids),
                "recent_requests_deleted": recent_deleted,
            },
            "history": history_result,
        }

    def delete_matching_requests(self, filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        filters = filters or {}
        history_result = self._history.delete_matching_requests(filters)
        with self._lock:
            before = len(self._recent)
            remaining = [
                item for item in self._recent
                if not self._matches_request_filters(self._summarize_request(item), filters)
            ]
            self._recent = deque(remaining, maxlen=self._recent_limit())
            recent_deleted = before - len(self._recent)
            self._invalidate_provider_activity_locked()
        return {
            "memory": {
                "filters": dict(filters),  # Shallow copy is sufficient
                "recent_requests_deleted": recent_deleted,
            },
            "history": history_result,
        }

    def record_request_start(
        self,
        request_id: str,
        *,
        client_format: str,
        endpoint: str,
        model: str,
        stream: bool,
        path: str,
        routing_trace: Any = None,
        client_ip: str = "",
        client_ip_source: str = "",
        user_agent: str = "",
        request_bytes: int = 0,
        request_profile: str = "",
        reasoning_effort: str = "",
        client_key: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = time.time()
        # Client virtual key snapshot (id/name/masked) taken at auth time.
        # Stored flat so it flows into the recent ring and the history store
        # unchanged; the masked preview is a display value, never the key.
        ck = client_key if isinstance(client_key, dict) else {}
        with self._lock:
            self._counters["requests_total"] += 1
            self._counters["requests_in_flight"] += 1
            self._inc_dict(self._counters["by_client_format"], client_format or "unknown")
            self._inc_dict(self._counters["by_endpoint"], endpoint or "unknown")
            self._inc_dict(self._counters["by_model"], model or "")
            self._counters_version += 1
            self._active[request_id] = {
                "request_id": request_id,
                "client_format": client_format or "unknown",
                "endpoint": endpoint or "unknown",
                "model": model or "",
                "stream": bool(stream),
                "path": path,
                "client_ip": str(client_ip or "")[:128],
                "client_ip_source": str(client_ip_source or "")[:64],
                "user_agent": str(user_agent or "")[:500],
                "request_bytes": max(0, int(request_bytes or 0)),
                "request_profile": str(request_profile or "")[:64],
                "reasoning_effort": str(reasoning_effort or "")[:32],
                "client_key_id": max(0, int(ck.get("client_key_id") or 0)),
                "client_key_name": str(ck.get("client_key_name") or "")[:80],
                "client_key_masked": str(ck.get("client_key_masked") or "")[:64],
                "started_at": now,
                "attempts": [],
                "_routing_trace": routing_trace,
            }

    def record_attempt(
        self,
        request_id: str,
        attempt: Any,
        *,
        outcome: str,
        error_type: str = "",
        reason: str = "",
        http_status: Optional[int] = None,
        usage: Optional[Dict[str, Any]] = None,
        duration_ms: Optional[int] = None,
        first_byte_ms: Optional[int] = None,
        upstream_headers_ms: Optional[int] = None,
        first_event_ms: Optional[int] = None,
        generation_wait_ms: Optional[int] = None,
        finish_reason: str = "",
        diagnostic_stage: str = "",
        upstream_error_summary: str = "",
        upstream_error_type: str = "",
        upstream_error_code: str = "",
        upstream_error_param: str = "",
        parameter_adaptations: Optional[list] = None,
        failure_owner: str = "",
        state_action: Optional[Dict[str, Any]] = None,
        conversion_details: Optional[Dict[str, Any]] = None,
    ) -> None:
        provider = str(getattr(attempt, "provider", "") or "unknown")
        upstream_format = str(getattr(attempt, "upstream_format", "") or "unknown")
        provider_model = str(getattr(attempt, "provider_model", "") or "")
        raw_key = str(getattr(attempt, "key", "") or "")
        item = {
            "attempt_no": int(getattr(attempt, "attempt_no", 0) or 0),
            "provider": provider,
            "key_index": int(getattr(attempt, "key_index", 0) or 0),
            "provider_model": provider_model,
            "upstream_format": upstream_format,
            "outcome": outcome,
        }
        if duration_ms is not None:
            item["duration_ms"] = max(0, int(duration_ms or 0))
        if first_byte_ms is not None:
            item["first_byte_ms"] = max(0, int(first_byte_ms or 0))
        if upstream_headers_ms is not None:
            item["upstream_headers_ms"] = max(0, int(upstream_headers_ms or 0))
        if first_event_ms is not None:
            item["first_event_ms"] = max(0, int(first_event_ms or 0))
        elif first_byte_ms is not None:
            item["first_event_ms"] = max(0, int(first_byte_ms or 0))
        if generation_wait_ms is not None:
            item["generation_wait_ms"] = max(0, int(generation_wait_ms or 0))
        if finish_reason:
            item["finish_reason"] = str(finish_reason)[:100]
        if raw_key:
            item["key_masked"] = self._mask_secret(raw_key)
            item["key_id"] = self._hash_secret_short(raw_key)
        if error_type:
            item["error_type"] = error_type
        if reason:
            item["reason"] = reason
        if failure_owner:
            item["failure_owner"] = str(failure_owner)
        if conversion_details:
            item["conversion_details"] = dict(conversion_details)
        if state_action:
            item["state_action"] = copy.deepcopy(state_action)
        if http_status is not None:
            item["http_status"] = int(http_status)
        for key, value in {
            "diagnostic_stage": diagnostic_stage,
            "upstream_error_summary": upstream_error_summary,
            "upstream_error_type": upstream_error_type,
            "upstream_error_code": upstream_error_code,
            "upstream_error_param": upstream_error_param,
        }.items():
            text = str(value or "").strip()
            if text:
                item[key] = text[:500]
        if parameter_adaptations:
            item["parameter_adaptations"] = copy.deepcopy(parameter_adaptations)
        usage_totals = normalize_usage(usage)
        if (
            usage_totals["input_tokens"] > 0
            or usage_totals["output_tokens"] > 0
            or usage_totals["total_tokens"] > 0
        ):
            priced = price_usage(
                self.cfg,
                provider,
                provider_model,
                usage_totals,
                resolve_missing=self._pricing.enabled,
            )
            cost_usd = safe_float(priced.get("cost_usd"))
            item["usage"] = usage_totals
            for key in empty_usage():
                item[key] = usage_totals[key]
            item["cost_usd"] = cost_usd
            item["cost_status"] = str(priced.get("cost_status") or "unpriced")
            item["pricing_source"] = str(priced.get("pricing_source") or "")
            if isinstance(priced.get("pricing_snapshot"), dict):
                item["pricing_snapshot"] = copy.deepcopy(priced["pricing_snapshot"])
            if item["cost_status"] == "pending":
                self._pricing.enqueue(provider, provider_model)

        trace = None
        with self._lock:
            self._counters["attempts_total"] += 1
            if outcome == "success":
                self._counters["attempts_success"] += 1
            else:
                self._counters["attempts_failed"] += 1
            prov = self._counters["by_provider"].setdefault(
                provider,
                {"attempts": 0, "success": 0, "failed": 0, "by_upstream_format": {}, "usage": empty_usage_with_cost()},
            )
            prov.setdefault("usage", empty_usage_with_cost())
            prov["attempts"] += 1
            if outcome == "success":
                prov["success"] += 1
                if (
                    usage_totals["input_tokens"] > 0
                    or usage_totals["output_tokens"] > 0
                    or usage_totals["total_tokens"] > 0
                ):
                    add_usage_totals(prov["usage"], usage_totals, cost_usd=cost_usd)
            else:
                prov["failed"] += 1
                if error_type:
                    self._inc_dict(self._counters["by_error_type"], error_type)
                if reason:
                    self._inc_dict(self._counters["by_failure_reason"], reason)
                if http_status is not None:
                    self._inc_dict(self._counters["by_attempt_http_status"], str(int(http_status)))
            self._inc_dict(prov["by_upstream_format"], upstream_format)
            self._counters_version += 1

            active = self._active.get(request_id)
            if active is not None:
                active.setdefault("attempts", []).append(item)
                trace = active.get("_routing_trace")

        if trace is not None and callable(getattr(trace, "record", None)):
            trace.record(
                "attempt_succeeded" if outcome == "success" else "attempt_failed",
                stage="upstream_result",
                owner=failure_owner,
                attempt_no=item["attempt_no"],
                provider=provider,
                key_index=item["key_index"],
                key_id=item.get("key_id", ""),
                key_masked=item.get("key_masked", ""),
                provider_model=provider_model,
                upstream_format=upstream_format,
                error_type=error_type,
                reason=reason,
                http_status=http_status,
                state_action=state_action or {},
            )

    def record_first_byte(self, request_id: str, first_byte_ms: Optional[int] = None) -> None:
        rid = str(request_id or "")
        if not rid:
            return
        now = time.time()
        with self._lock:
            active = self._active.get(rid)
            if active is None:
                return
            if int(active.get("first_byte_ms") or 0) > 0:
                return
            if first_byte_ms is None:
                first_byte_ms = int((now - float(active.get("started_at") or now)) * 1000)
            active["first_byte_ms"] = max(0, int(first_byte_ms or 0))

    def update_reasoning_effort(self, request_id: str, effort: str) -> None:
        """Overwrite the request's displayed thinking intensity.

        The field is captured from the client payload at request start; when a
        model-route override replaces it upstream, the effective value is what
        the request log should show.
        """
        rid = str(request_id or "")
        if not rid:
            return
        with self._lock:
            active = self._active.get(rid)
            if active is None:
                return
            active["reasoning_effort"] = str(effort or "")[:32]

    def model_keys_matching(self, model: str) -> List[Tuple[str, str]]:
        """Historical (provider, provider_model) keys whose lookup keys intersect
        the given model name (used to scope pricing recalculations)."""
        target = set(_model_lookup_keys(model))
        if not target:
            return []
        try:
            keys = self._history.distinct_model_keys()
        except Exception:
            return []
        return [
            (provider, provider_model)
            for provider, provider_model in keys
            if target.intersection(_model_lookup_keys(provider_model))
        ]

    def recalculate_model_costs(self, model_keys: List[Tuple[str, str]]) -> Dict[str, Any]:
        """Reprice stored history rows after an out-of-band pricing change.

        Manual overrides edited in the dashboard (or AA summaries refreshed)
        must reach already-recorded requests, not only future ones; keys whose
        price no longer resolves are re-enqueued with the background resolver.
        """
        keys = [
            (str(provider or ""), str(provider_model or ""))
            for provider, provider_model in (model_keys or [])
            if str(provider or "") and str(provider_model or "")
        ]
        result: Dict[str, Any] = {"attempts_updated": 0, "requests_updated": 0, "unresolved": [], "enqueued": 0}
        if not keys:
            return result
        try:
            result.update(self._history.recalculate_model_costs(self.cfg, keys))
        except Exception:
            return result
        enqueued = 0
        for provider, provider_model in result.get("unresolved") or []:
            try:
                if self._pricing.enqueue(provider, provider_model):
                    enqueued += 1
            except Exception:
                continue
        result["enqueued"] = enqueued
        return result

    def add_usage_listener(self, listener) -> None:
        """Register a callable(recent_item) invoked after each request ends."""
        if callable(listener) and listener not in self._usage_listeners:
            self._usage_listeners.append(listener)

    def is_request_active(self, request_id: str) -> bool:
        """Whether record_request_start ran and record_request_end has not.

        Fatal guards consult this before closing a request out: a second
        record_request_end would double-count the status counters and
        decrement requests_in_flight again (stealing a slot from another
        in-flight request).
        """
        with self._lock:
            return str(request_id) in self._active

    def record_request_end(
        self,
        request_id: str,
        *,
        status_code: int,
        error: str = "",
        usage: Optional[Dict[str, Any]] = None,
        cost_usd: Optional[float] = None,
    ) -> None:
        now = time.time()
        with self._lock:
            active = self._active.pop(request_id, None)
            if self._counters["requests_in_flight"] > 0:
                self._counters["requests_in_flight"] -= 1
            status_key = str(int(status_code or 0))
            self._inc_dict(self._counters["by_status"], status_key)
            if int(status_code or 0) < 400:
                self._counters["requests_success"] += 1
            else:
                self._counters["requests_failed"] += 1
            self._counters_version += 1

        if active is None:
            # No matching record_request_start. The row is then a stub: its
            # duration/attempts/trace are unknown rather than zero, so mark
            # it instead of presenting it as a normal request (a reset or a
            # start/end lifecycle mismatch would otherwise look like
            # "0ms, 0 attempts, unknown endpoint" with a real provider error).
            active = {"request_id": request_id, "started_at": now, "attempts": [], "synthetic": True}
        duration_ms = int((now - float(active.get("started_at") or now)) * 1000)
        attempts_list = active.get("attempts") or []
        for attempt_item in attempts_list:
            if str(attempt_item.get("cost_status") or "") != "pending":
                continue
            snapshot = self._pricing.local_snapshot(
                str(attempt_item.get("provider") or ""),
                str(attempt_item.get("provider_model") or ""),
            )
            if not snapshot:
                continue
            refreshed = price_usage(
                self.cfg,
                str(attempt_item.get("provider") or ""),
                str(attempt_item.get("provider_model") or ""),
                attempt_item.get("usage") or attempt_item,
                resolve_missing=False,
            )
            attempt_item["cost_usd"] = safe_float(refreshed.get("cost_usd"))
            attempt_item["cost_status"] = str(refreshed.get("cost_status") or "unpriced")
            attempt_item["pricing_source"] = str(refreshed.get("pricing_source") or "")
            attempt_item["pricing_snapshot"] = snapshot
        usage_totals = normalize_usage(usage)
        cost_total = safe_float(cost_usd)
        has_req_usage = (
            usage_totals["input_tokens"] > 0
            or usage_totals["output_tokens"] > 0
            or usage_totals["total_tokens"] > 0
        )
        if not has_req_usage:
            usage_totals, cost_total = aggregate_attempt_usage(attempts_list)
            has_req_usage = (
                usage_totals["input_tokens"] > 0
                or usage_totals["output_tokens"] > 0
                or usage_totals["total_tokens"] > 0
            )
        cost_status, pricing_source, pricing_snapshot = aggregate_attempt_pricing(attempts_list)
        recent_item = {
            "request_id": request_id,
            "client_format": active.get("client_format", "unknown"),
            "endpoint": active.get("endpoint", "unknown"),
            "model": active.get("model", ""),
            "stream": bool(active.get("stream", False)),
            "path": active.get("path", ""),
            "client_ip": active.get("client_ip", ""),
            "client_ip_source": active.get("client_ip_source", ""),
            "user_agent": active.get("user_agent", ""),
            "request_bytes": max(0, int(active.get("request_bytes") or 0)),
            "request_profile": active.get("request_profile", ""),
            "reasoning_effort": active.get("reasoning_effort", ""),
            "client_key_id": int(active.get("client_key_id") or 0),
            "client_key_name": str(active.get("client_key_name") or ""),
            "client_key_masked": str(active.get("client_key_masked") or ""),
            "status_code": int(status_code or 0),
            "duration_ms": max(0, duration_ms),
            "first_byte_ms": max(0, int(active.get("first_byte_ms") or 0)),
            "attempts": list(attempts_list),
            "finished_at": int(now),
        }
        if active.get("synthetic"):
            recent_item["synthetic"] = True
        trace = active.get("_routing_trace")
        if trace is not None and callable(getattr(trace, "snapshot", None)):
            recent_item["routing_trace"] = trace.snapshot()
        if has_req_usage:
            recent_item["usage"] = usage_totals
            for key in empty_usage():
                recent_item[key] = usage_totals[key]
            recent_item["cost_usd"] = round(cost_total, 10)
            recent_item["cost_status"] = cost_status
            recent_item["pricing_source"] = pricing_source
            if pricing_snapshot:
                recent_item["pricing_snapshot"] = pricing_snapshot
        if error:
            recent_item["error"] = str(error)[:500]
        is_admin_probe = (
            str(active.get("client_format") or "") == "admin_probe"
            or str(active.get("endpoint") or "") == "key_test"
        )
        profile_key = str(active.get("request_profile") or "plain")
        model_key = str(active.get("model") or "")
        with self._lock:
            if has_req_usage:
                add_usage_totals(self._counters["usage"], usage_totals, cost_usd=cost_total)
                model_usage = self._counters["by_model_usage"].setdefault(
                    model_key,
                    empty_usage_with_cost(),
                )
                add_usage_totals(model_usage, usage_totals, cost_usd=cost_total)
                self._counters_version += 1
            self._sync_o1_caches_locked()
            self._recent.appendleft(recent_item)
            self._recent_seq += 1
            self._record_o1_item_locked(recent_item, self._recent_seq)
            self._o1_recent_sig = (
                len(self._recent),
                id(self._recent[0]) if self._recent else None,
            )
            if self._first_event_stats_cache:
                for attempt_item in attempts_list:
                    self._first_event_stats_cache.pop(
                        (str(attempt_item.get("provider") or ""), model_key, profile_key),
                        None,
                    )
            self._failure_summary_cache = None  # Invalidate cache
            self._invalidate_provider_activity_locked()
            if not is_admin_probe:
                self._last_request_finished_at = now
                _migrated = getattr(self, "_migrated_to", None)
                if _migrated is not None and _migrated is not self:
                    with _migrated._lock:
                        _migrated._last_request_finished_at = now
        migrated = getattr(self, "_migrated_to", None)
        history_target = (
            migrated._history
            if migrated is not None
            and migrated is not self
            and getattr(migrated, "_history", None) is not None
            else self._history
        )
        history_target.record_request(recent_item)
        # Client-key quota accounting and other usage sinks run outside the
        # counters lock; listener failures must never break the response path.
        if self._usage_listeners:
            for _listener in list(self._usage_listeners):
                try:
                    _listener(recent_item)
                except Exception:
                    pass

    def snapshot(self) -> Dict[str, Any]:
        # NH1: deep-copy the counters under the lock. The previous shallow
        # ``dict(self._counters)`` shared the nested by_provider / by_model /
        # by_error_type dicts by reference, so a concurrent record_attempt()
        # (which does ``by_provider.setdefault(...)`` under the lock) could
        # mutate one of them while _with_derived_counters() iterated it
        # outside the lock → "dictionary changed size during iteration".
        with self._lock:
            processed_counters = self._get_derived_counters_locked()
            recent = list(self._recent)
            active = list(self._active.values()) if self._active else []
            cached_failure = self._failure_summary_cache

        failure_summary = cached_failure if cached_failure is not None else self._failure_summary_from_requests(recent)
        if cached_failure is None:
            with self._lock:
                self._failure_summary_cache = failure_summary
        active_requests = self._build_active_requests(active) if active else []

        return {
            "started_at": int(self._started_at),
            "uptime_s": int(time.time() - self._started_at),
            "counters": processed_counters,
            "failure_summary": failure_summary,
            "recent_requests": recent,
            "active_requests": active_requests,
        }

    def snapshot_lite(self) -> Dict[str, Any]:
        """Lightweight snapshot for high-frequency polling.

        Same shape as snapshot() but omits recent_requests (the ~hundreds of KB
        payload that only the requests view and detail drawers actually need).
        counters and failure_summary are still included because they are cheap
        and drive every dashboard view.
        """
        with self._lock:
            processed_counters = self._get_derived_counters_locked()
            cached_failure = self._failure_summary_cache
            recent = list(self._recent) if cached_failure is None else None
            active = list(self._active.values()) if self._active else []

        failure_summary = cached_failure if cached_failure is not None else self._failure_summary_from_requests(recent)
        if cached_failure is None:
            with self._lock:
                self._failure_summary_cache = failure_summary
        active_requests = self._build_active_requests(active) if active else []

        return {
            "started_at": int(self._started_at),
            "uptime_s": int(time.time() - self._started_at),
            "counters": processed_counters,
            "failure_summary": failure_summary,
            "active_requests": active_requests,
        }

    def _build_active_requests(self, active: list) -> list:
        """Build active request summaries from the active dict values.

        Shared by snapshot() and snapshot_lite() to avoid code duplication.
        """
        active_requests = []
        now = time.time()
        for item in active:
            attempts = item.get("attempts") or []
            active_requests.append({
                "request_id": item.get("request_id"),
                "client_format": item.get("client_format"),
                "endpoint": item.get("endpoint"),
                "model": item.get("model"),
                "stream": item.get("stream"),
                "path": item.get("path"),
                "duration_ms": int((now - float(item.get("started_at") or now)) * 1000),
                "first_byte_ms": int(item.get("first_byte_ms") or 0),
                "attempts": self._copy_value(list(attempts)),
                "routing_trace": (
                    item.get("_routing_trace").snapshot()
                    if item.get("_routing_trace") is not None
                    and callable(getattr(item.get("_routing_trace"), "snapshot", None))
                    else []
                ),
            })
        return active_requests

    def record_health_probe(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """Record an internal provider health probe without counting it as traffic."""
        if not isinstance(event, dict):
            event = {}
        item = {
            "ts": int(event.get("ts") or time.time()),
            "provider": str(event.get("provider") or ""),
            "key_index": int(event.get("key_index") if event.get("key_index") is not None else -1),
            "key_id": str(event.get("key_id") or ""),
            "model": str(event.get("model") or ""),
            "model_source": str(event.get("model_source") or ""),
            "upstream_model": str(event.get("upstream_model") or ""),
            "format": str(event.get("format") or ""),
            "outcome": str(event.get("outcome") or "skipped"),
            "reason": str(event.get("reason") or ""),
            "action": str(event.get("action") or ""),
        }
        for key in ("http_status", "latency_ms", "cooldown_s", "provider_cooldown_s"):
            if event.get(key) is not None:
                try:
                    item[key] = max(0, int(event.get(key) or 0))
                except Exception:
                    pass
        if event.get("error_type"):
            item["error_type"] = str(event.get("error_type") or "")
        if event.get("idle_tier"):
            item["idle_tier"] = str(event.get("idle_tier") or "")
        if event.get("next_probe_in_s") is not None:
            try:
                item["next_probe_in_s"] = max(0, int(event.get("next_probe_in_s") or 0))
            except Exception:
                pass
        with self._lock:
            self._health_probe_events.appendleft(item)
            # Auto routing uses real requests only. Keep those aggregates warm.
            self._probe_version += 1
            self._provider_activity_cache = {
                key: value for key, value in self._provider_activity_cache.items() if not key[3]
            }
        # Durable copy: the in-memory deque is capped (~200 events shared by
        # every provider) and lost on restart, which made patrol records
        # vanish long before the next 6-12h patrol round. SQLite keeps a
        # full retention-days window so 24h probe counts and the activity
        # panel survive restarts and deque turnover. Best-effort: a history
        # failure must never break the probe path.
        history = getattr(self, "_history", None)
        if history is not None:
            try:
                history.record_probe_event(item)
            except Exception:
                pass
        return item

    def health_probe_summary(self, provider: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
        try:
            limit = max(1, min(200, int(limit)))
        except Exception:
            limit = 20
        provider_filter = str(provider or "")
        with self._lock:
            events = list(self._health_probe_events)
        if provider_filter:
            events = [event for event in events if str(event.get("provider") or "") == provider_filter]
        events = events[:limit]
        return {
            "events": [self._copy_value(event) for event in events],
            "last": self._copy_value(events[0]) if events else None,
        }

    def latest_successful_model_for_provider(self, provider: str) -> Optional[str]:
        name = str(provider or "")
        if not name:
            return None
        with self._lock:
            self._sync_o1_caches_locked()
            entry = self._latest_success_by_provider.get(name)
            if entry is not None and entry[0] >= self._recent_seq - len(self._recent) + 1:
                return entry[1]
        return None

    def latest_successful_model_for_key(self, provider: str, key_index: int) -> Optional[str]:
        """Return the provider_model from the most recent successful attempt
        made with a *specific key* of a provider.

        Keys of one provider can behave differently (per-key model maps,
        per-key quotas/permissions), so the patrol prefers the model that
        THIS key last succeeded with before falling back to provider-level
        recent successes.
        """
        name = str(provider or "")
        try:
            index = int(key_index)
        except (TypeError, ValueError):
            return None
        if not name or index < 0:
            return None
        with self._lock:
            self._sync_o1_caches_locked()
            entry = self._latest_success_by_key.get((name, index))
            if entry is not None and entry[0] >= self._recent_seq - len(self._recent) + 1:
                return entry[1]
        return None

    def latest_successful_model_global(self) -> Optional[str]:
        """Return the model from the most recent successful request across ALL providers.

        Iterates ``_recent`` (newest first) and returns the first success's
        provider_model.  This is the correct way to find "what model the user
        most recently used" — as opposed to iterating providers in config order
        and taking the last non-None result, which ignores temporal ordering.
        """
        with self._lock:
            self._sync_o1_caches_locked()
            entry = self._latest_success_global
            if entry is not None and entry[0] >= self._recent_seq - len(self._recent) + 1:
                return entry[1]
        return None

    def recent_real_success_at(self, provider: str, model: str = "") -> float:
        provider = str(provider or "")
        model = str(model or "").strip()
        with self._lock:
            self._sync_o1_caches_locked()
            entry = self._recent_real_success_ts.get((provider, model))
            if entry is not None and entry[0] >= self._recent_seq - len(self._recent) + 1:
                return entry[1]
        return 0.0

    def provider_activity_summary(
        self, limit: int = 60, include_events: bool = False, include_probes: bool = True
    ) -> Dict[str, Dict[str, Any]]:
        """Aggregate per-provider recent activity in a single pass.

        Replaces the frontend pattern of calling providerActivity(name) per
        provider, each of which re-scanned all recent_requests. Returns one
        entry per provider with the same derived fields the frontend consumed:
        total/ok/warn/bad counts, successRate, latestLatency, avgLatency,
        lastError. The per-event list is omitted by default because it is only
        consumed by the provider drawer's recent-activity panel, not by the
        provider table or overview cards — emitting it for every provider on
        every 5s poll made this the single largest admin payload.

        ``limit`` matches the frontend's events.slice(-60) window so numbers
        stay consistent with the previous client-side computation.
        """
        try:
            limit = max(1, min(200, int(limit)))
        except Exception:
            limit = 60
        with self._lock:
            self._sync_o1_caches_locked()
            cache_key = (
                self._provider_activity_version,
                limit,
                bool(include_events),
                bool(include_probes),
            )
            cached = self._provider_activity_cache.get(cache_key)
            if cached is not None:
                return cached
            version = self._provider_activity_version
            probe_version = self._probe_version
            recent = list(self._recent)  # Reference, don't copy
            probe_events = list(self._health_probe_events) if include_probes else ()
        summary = self._provider_activity_from_recent(recent, limit, include_events=include_events)
        if include_probes:
            cutoff = int(time.time()) - 86400
            history = getattr(self, "_history", None)
            durable_counts = None
            durable_latest = None
            if history is not None:
                # Cache durable SQLite probe summaries per (probe_version, 60s bucket)
                # so normal LLM request completions do not re-scan tens of thousands
                # of probe_events rows when no new probe has been recorded.
                durable_key = (probe_version, cutoff // 60)
                with self._lock:
                    cached_durable = getattr(self, "_durable_probe_cache", None)
                if cached_durable is not None and cached_durable[0] == durable_key:
                    durable_counts, durable_latest = cached_durable[1], cached_durable[2]
                else:
                    durable_counts = history.probe_event_counts(cutoff)
                    durable_latest = history.latest_probe_events(cutoff)
                    with self._lock:
                        self._durable_probe_cache = (durable_key, durable_counts, durable_latest)
            self._merge_health_probe_summary(
                summary, probe_events, limit,
                include_events=include_events,
                durable_counts=durable_counts,
                durable_latest=durable_latest,
            )
        with self._lock:
            if version == self._provider_activity_version and (not include_probes or probe_version == self._probe_version):
                self._provider_activity_cache[cache_key] = summary
        return summary

    def _invalidate_provider_activity_locked(self) -> None:
        self._provider_activity_version += 1
        self._provider_activity_cache.clear()

    def provider_health_scores(
        self, router_snapshot: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Compute a 0–100 health score for each provider.

        The score combines four signals:
        - **Success rate** (0–50 pts): based on recent attempt outcomes.
        - **Latency** (0–20 pts): penalised when avg latency exceeds thresholds.
        - **Key availability** (0–20 pts): fraction of usable / total keys.
        - **Availability state** (0–10 pts): docked if provider is in cooldown
          or hard-failed.

        Returns ``{"providers": {name: {score, grade, ...}}, "overall": int}``.
        """
        activity = self.provider_activity_summary(
            limit=60, include_events=False, include_probes=False
        )
        providers_state = {}
        if router_snapshot and isinstance(router_snapshot.get("providers"), dict):
            providers_state = router_snapshot["providers"]

        result: Dict[str, Any] = {"providers": {}, "overall": 0}
        scores: list[int] = []

        # Gather all provider names from both activity and router state.
        all_names = set(activity.keys()) | set(providers_state.keys())

        for name in sorted(all_names):
            act = activity.get(name) or {}
            state = providers_state.get(name) or {}

            # --- Success rate component (0–50) ---
            total = int(act.get("healthTotal", act.get("total")) or 0)
            ok = int(act.get("healthOk", act.get("ok")) or 0)
            bad = int(act.get("bad") or 0)
            if total > 0:
                success_rate = ok / total
            else:
                success_rate = 1.0  # no data → assume healthy
            success_pts = round(success_rate * 50)

            # --- Latency component (0–20) ---
            avg_latency = int(act.get("avgLatency") or 0)
            if avg_latency == 0:
                latency_pts = 20  # no data → full marks
            elif avg_latency < 800:
                latency_pts = 20
            elif avg_latency < 2500:
                latency_pts = 14
            elif avg_latency < 6000:
                latency_pts = 8
            else:
                latency_pts = 2

            # --- Key availability component (0–20) ---
            key_total = int(state.get("key_count") or 0)
            key_usable = int(state.get("available_key_count") or 0)
            if key_total > 0:
                key_pts = round((key_usable / key_total) * 20)
            else:
                key_pts = 20  # no key data → assume fine

            # --- Availability state component (0–10) ---
            config_enabled = bool(state.get("config_enabled", True))
            runtime_enabled = bool(state.get("runtime_enabled", True))
            available = bool(state.get("available", True))
            has_hard_failure = bool(state.get("has_hard_failure", False))
            cooldown = int(state.get("cooldown_remaining_s") or 0)

            if not config_enabled or not runtime_enabled:
                avail_pts = 0
            elif has_hard_failure:
                avail_pts = 2
            elif cooldown > 0:
                avail_pts = 4
            elif not available:
                avail_pts = 5
            else:
                avail_pts = 10

            score = success_pts + latency_pts + key_pts + avail_pts
            score = max(0, min(100, score))

            # Grade
            if score >= 90:
                grade = "excellent"
            elif score >= 75:
                grade = "good"
            elif score >= 50:
                grade = "fair"
            elif score >= 25:
                grade = "poor"
            else:
                grade = "critical"

            result["providers"][name] = {
                "score": score,
                "grade": grade,
                "success_rate": round(success_rate, 4) if total > 0 else None,
                "avg_latency_ms": avg_latency,
                "key_usable": key_usable,
                "key_total": key_total,
                "available": available,
                "cooldown_remaining_s": cooldown,
                "has_hard_failure": has_hard_failure,
                "config_enabled": config_enabled,
                "runtime_enabled": runtime_enabled,
                "last_error": act.get("lastError"),
                "components": {
                    "success": success_pts,
                    "latency": latency_pts,
                    "keys": key_pts,
                    "availability": avail_pts,
                },
            }
            scores.append(score)

        # Overall score = average of all provider scores (or 100 if none).
        result["overall"] = round(sum(scores) / len(scores)) if scores else 100
        return result

    def provider_activity_for(
        self, provider: str, limit: int = 60
    ) -> Optional[Dict[str, Any]]:
        """Return the full activity entry (with events) for a single provider.

        Used by the provider drawer's recent-activity panel, which only needs
        one provider's events. Cheaper than computing the full per-provider
        aggregate when only one provider is on screen.
        """
        try:
            limit = max(1, min(200, int(limit)))
        except Exception:
            limit = 60
        with self._lock:
            recent = list(self._recent)  # Reference, don't copy
            probe_events = list(self._health_probe_events)
        summary = self._provider_activity_from_recent(recent, limit, include_events=True)
        cutoff = int(time.time()) - 86400
        history = getattr(self, "_history", None)
        durable_counts = None
        durable_latest = None
        durable_events = None
        if history is not None:
            durable_counts = history.probe_event_counts(cutoff)
            durable_latest = history.latest_probe_events(cutoff)
            durable_events = {provider: (history.probe_events_for(provider, cutoff, limit) or [])}
        self._merge_health_probe_summary(
            summary, probe_events, limit,
            include_events=True,
            durable_counts=durable_counts,
            durable_latest=durable_latest,
            durable_events=durable_events,
        )
        return summary.get(provider)

    @classmethod
    def _merge_health_probe_summary(
        cls,
        summary: Dict[str, Dict[str, Any]],
        probe_events: Any,
        limit: int,
        *,
        include_events: bool,
        durable_counts: Optional[Dict[str, Dict[str, int]]] = None,
        durable_latest: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = None,
        durable_events: Optional[Dict[str, list]] = None,
    ) -> None:
        per_provider: Dict[str, list] = {}
        for event in probe_events or []:
            provider = str(event.get("provider") or "")
            if not provider:
                continue
            per_provider.setdefault(provider, []).append(event)
        all_providers = set(per_provider.keys())
        for mapping in (durable_counts, durable_latest, durable_events):
            for provider in (mapping or {}):
                all_providers.add(str(provider))
        cutoff = time.time() - 86400
        for provider in all_providers:
            events = per_provider.get(provider) or []
            events.sort(key=lambda item: int(item.get("ts") or 0), reverse=True)
            clipped = events[:limit]
            durable_provider_counts = (durable_counts or {}).get(provider) or {}
            durable_provider_latest = (durable_latest or {}).get(provider) or {}
            # Merge the durable (SQLite) event list into the per-provider
            # window so the drawer shows deque-fresh plus deque-evicted rows.
            seen_sigs = {cls._probe_event_signature(kept) for kept in clipped}
            for event in (durable_events or {}).get(provider) or []:
                sig = cls._probe_event_signature(event)
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    clipped.append(event)
            clipped.sort(key=lambda item: int(item.get("ts") or 0), reverse=True)
            clipped = clipped[:limit]
            bucket = summary.setdefault(
                provider,
                {
                    "total": 0,
                    "ok": 0,
                    "warn": 0,
                    "bad": 0,
                    "successRate": None,
                    "latestLatency": 0,
                    "avgLatency": 0,
                    "lastError": None,
                },
            )
            bucket["lastProbe"] = cls._copy_value(clipped[0]) if clipped else None
            # Probe-pressure visibility: probes this provider attracted in the
            # last 24h. Counts come from SQLite when history is enabled (the
            # in-memory deque is a small shared ring, so its numbers are only
            # a lower bound); otherwise they fall back to the deque window.
            patrol_count = sum(
                1 for event in events
                if str(event.get("idle_tier") or "") == "patrol" and int(event.get("ts") or 0) >= cutoff
            )
            readiness_count = sum(
                1 for event in events
                if str(event.get("idle_tier") or "") != "patrol" and int(event.get("ts") or 0) >= cutoff
            )
            if durable_provider_counts:
                patrol_count = max(patrol_count, int(durable_provider_counts.get("patrol") or 0))
                readiness_count = max(readiness_count, int(durable_provider_counts.get("readiness") or 0))
            bucket["probeCount24h"] = patrol_count + readiness_count
            bucket["probeCount24hPatrol"] = patrol_count
            bucket["probeCount24hReadiness"] = readiness_count
            # Per-tier latest probe so the overview can render one chip per
            # checker (readiness vs patrol) instead of a single mixed chip.
            # SQLite is authoritative; a same-event row still in the deque
            # (async write lag) can only be equal-or-newer, so take the newer.
            for tier, latest in (durable_provider_latest or {}).items():
                key = "lastProbePatrol" if tier == "patrol" else "lastProbeReadiness"
                bucket[key] = cls._copy_value(latest) if latest else None
            deque_patrol = next(
                (event for event in clipped if str(event.get("idle_tier") or "") == "patrol"),
                None,
            )
            stored_patrol = bucket.get("lastProbePatrol")
            if deque_patrol and (
                not stored_patrol
                or int(deque_patrol.get("ts") or 0) >= int(stored_patrol.get("ts") or 0)
            ):
                bucket["lastProbePatrol"] = cls._copy_value(deque_patrol)
            deque_readiness = next(
                (event for event in clipped if str(event.get("idle_tier") or "") != "patrol"),
                None,
            )
            stored_readiness = bucket.get("lastProbeReadiness")
            if deque_readiness and (
                not stored_readiness
                or int(deque_readiness.get("ts") or 0) >= int(stored_readiness.get("ts") or 0)
            ):
                bucket["lastProbeReadiness"] = cls._copy_value(deque_readiness)
            if include_events:
                bucket["probeEvents"] = [cls._copy_value(event) for event in clipped]

    @staticmethod
    def _probe_event_signature(event: Dict[str, Any]) -> tuple:
        return (
            int(event.get("ts") or 0),
            str(event.get("provider") or ""),
            int(event.get("key_index") if event.get("key_index") is not None else -1),
            str(event.get("model") or ""),
            str(event.get("idle_tier") or ""),
            str(event.get("outcome") or ""),
            str(event.get("action") or ""),
            int(event.get("latency_ms") if event.get("latency_ms") is not None else -1),
            int(event.get("http_status") if event.get("http_status") is not None else -1),
        )

    @classmethod
    def _provider_activity_from_recent(
        cls, recent: Any, limit: int, *, include_events: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        """One-pass aggregation mirroring the prior frontend providerActivity().

        Per request, a provider is credited when one of its attempts ran or it
        was the routing_summary.final_provider. tone/latency rules match the
        legacy client code exactly so dashboards do not visibly change.

        When *include_events* is False (the default — the 5s poll path), event
        dicts are never materialised; lightweight tuples are used internally
        and only the aggregate counts plus a single *lastError* dict are built.
        """
        per_provider: Dict[str, Dict[str, Any]] = {}
        for item in recent or []:
            attempts = item.get("attempts") or []
            routing_summary = item.get("routing_summary") or {}
            final_provider = str(routing_summary.get("final_provider") or "")
            status_code = int(item.get("status_code") or 0)
            request_status = "success" if status_code and status_code < 400 else "failed"
            item_error = item.get("error")
            request_id = str(item.get("request_id") or "")
            finished_at = int(item.get("finished_at") or 0)
            model = str(item.get("model") or "-")

            # The request-level first_byte_ms is the authoritative latency
            # metric for provider activity bars — it reflects how fast the
            # provider responded with its first token, not the full streaming
            # duration which can be minutes for long completions.
            request_first_byte = int(item.get("first_byte_ms") or 0)

            # Build involved-providers map without a per-iteration closure.
            involved: Dict[str, Dict[str, Any]] = {}
            for attempt in attempts:
                name = str(attempt.get("provider") or "")
                if not name:
                    continue
                entry = involved.get(name)
                if entry is None:
                    entry = {"success": False, "failed_reason": "", "health_relevant_failure": False}
                    involved[name] = entry
                if str(attempt.get("outcome") or "") == "success":
                    entry["success"] = True
                    # Prefer attempt-level first_byte_ms (per-attempt TTFB);
                    # fall back to duration_ms if first_byte_ms not recorded.
                    fb = int(attempt.get("first_byte_ms") or 0)
                    if fb > 0:
                        entry["first_byte_ms"] = fb
                    dur = int(attempt.get("duration_ms") or 0)
                    if dur > 0:
                        entry["duration_ms"] = dur
                else:
                    error_type = str(attempt.get("error_type") or "")
                    reason = attempt.get("reason") or error_type or ""
                    if error_type not in ("client_error", "provider_compat"):
                        entry["health_relevant_failure"] = True
                    if reason and not entry.get("failed_reason"):
                        entry["failed_reason"] = str(reason)

            if final_provider and final_provider not in involved:
                involved[final_provider] = {"success": False, "failed_reason": "", "health_relevant_failure": False}

            for name, entry in involved.items():
                success_here = bool(entry.get("success"))
                final_success = request_status == "success" and name == final_provider
                if success_here or final_success:
                    tone = "ok"
                elif request_status == "success":
                    tone = "warn"
                else:
                    tone = "bad"
                health_outcome = "ok" if (success_here or final_success) else (
                    "bad" if entry.get("health_relevant_failure") else "ignore"
                )
                reason = entry.get("failed_reason") or (item_error if tone != "ok" else "") or request_status
                # Use per-attempt first_byte_ms when available; fall back to
                # per-attempt duration_ms; finally fall back to request-level
                # first_byte_ms. This ensures failover scenarios correctly
                # attribute latency to the winning provider, not the global TTFB.
                attempt_fb = int(entry.get("first_byte_ms") or 0)
                attempt_dur = int(entry.get("duration_ms") or 0)
                latency = 0
                if success_here or final_success:
                    if attempt_fb > 0:
                        latency = attempt_fb
                    elif attempt_dur > 0:
                        latency = attempt_dur
                    elif request_first_byte > 0:
                        latency = request_first_byte

                # Lightweight tuple instead of full dict — saves dict allocation
                # for every event on the poll path.
                # (ts, tone, latency, reason, request_id, model, status, health_outcome)
                tup = (finished_at, tone, latency, str(reason or "-"), request_id, model, request_status, health_outcome)

                bucket = per_provider.get(name)
                if bucket is None:
                    bucket = {
                        "_tuples": [],
                        "total": 0,
                        "ok": 0,
                        "warn": 0,
                        "bad": 0,
                        "successRate": None,
                        "latestLatency": 0,
                        "avgLatency": 0,
                        "lastError": None,
                    }
                    per_provider[name] = bucket
                bucket["_tuples"].append(tup)
                bucket["total"] += 1

        for name, bucket in per_provider.items():
            tuples = bucket.pop("_tuples")
            # recent_items are appendleft (newest first); sort ascending then clip.
            tuples.sort(key=lambda t: t[0])
            clipped = tuples[-limit:]
            total = len(clipped)
            ok = warn = bad = 0
            latency_sum = 0
            latency_count = 0
            latest_latency = 0
            last_error_tup = None
            health_total = 0
            health_ok = 0

            for tup in clipped:
                t = tup[1]
                if t == "ok":
                    ok += 1
                elif t == "warn":
                    warn += 1
                else:
                    bad += 1
                lat = tup[2]
                if lat > 0:
                    latency_sum += lat
                    latency_count += 1
                    latest_latency = lat
                if t != "ok":
                    last_error_tup = tup  # ascending order → last assignment wins
                if tup[7] != "ignore":
                    health_total += 1
                    if tup[7] == "ok":
                        health_ok += 1

            bucket["total"] = total
            bucket["ok"] = ok
            bucket["warn"] = warn
            bucket["bad"] = bad
            bucket["latestLatency"] = latest_latency
            bucket["avgLatency"] = round(latency_sum / latency_count) if latency_count else 0
            bucket["successRate"] = (ok / total) if total else None
            bucket["healthTotal"] = health_total
            bucket["healthOk"] = health_ok

            if last_error_tup is not None:
                bucket["lastError"] = {
                    "requestId": last_error_tup[4],
                    "ts": last_error_tup[0],
                    "model": last_error_tup[5],
                    "tone": last_error_tup[1],
                    "reason": last_error_tup[3],
                    "latencyMs": last_error_tup[2],
                    "status": last_error_tup[6],
                }
            else:
                bucket["lastError"] = None

            if include_events:
                bucket["events"] = [
                    {
                        "requestId": tup[4],
                        "ts": tup[0],
                        "model": tup[5],
                        "tone": tup[1],
                        "reason": tup[3],
                        "latencyMs": tup[2],
                        "status": tup[6],
                    }
                    for tup in clipped
                ]
        return per_provider

    def list_requests(
        self,
        *,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        filters = filters or {}
        try:
            limit = max(1, min(500, int(limit)))
        except Exception:
            limit = 50
        try:
            offset = max(0, int(offset))
        except Exception:
            offset = 0

        history = self._history.list_requests(filters=filters, limit=limit, offset=offset)
        if history is not None:
            return history

        with self._lock:
            items = list(self._recent)  # Reference, don't copy
        
        # Process outside the lock
        summarized_items = [self._summarize_request(item) for item in items]

        filtered = [item for item in summarized_items if self._matches_request_filters(item, filters)]
        return {
            "source": "memory",
            "total": len(filtered),
            "limit": limit,
            "offset": offset,
            "filters": dict(filters),  # Shallow copy is sufficient
            "items": filtered[offset : offset + limit],
        }

    def _current_model_support(self, client_model: str) -> list:
        try:
            import model_registry

            providers_cfg = (self.cfg.get("providers") or {})
            matches = model_registry.find_providers_for_model(self.cfg, client_model)
            seen = set()
            support = []
            for match in matches:
                provider = str(match.get("provider") or "")
                provider_model = str(match.get("raw_model") or client_model)
                if not provider or provider in seen:
                    continue
                seen.add(provider)
                pcfg = providers_cfg.get(provider) or {}
                raw_formats = pcfg.get("formats") or {}
                if isinstance(raw_formats, dict) and raw_formats:
                    formats = sorted(
                        str(fmt)
                        for fmt, entry in raw_formats.items()
                        if not isinstance(entry, dict) or entry.get("enabled", True)
                    )
                else:
                    formats = ["chat_completions"]
                keys = pcfg.get("keys") or []
                key_states = []
                for key_index in range(len(keys)):
                    state = model_registry.key_supports_provider_model(
                        self.cfg,
                        provider,
                        key_index,
                        client_model,
                        provider_model,
                    )
                    key_states.append(
                        {"key_index": key_index, "support": "yes" if state is True else "no" if state is False else "unknown"}
                    )
                support.append(
                    {
                        "provider": provider,
                        "provider_model": provider_model,
                        "match_type": str(match.get("match_type") or "declared"),
                        "enabled": bool(pcfg.get("enabled", True)),
                        "formats": formats,
                        "key_coverage": {
                            "total": len(key_states),
                            "eligible": sum(1 for item in key_states if item["support"] != "no"),
                            "known_supported": sum(1 for item in key_states if item["support"] == "yes"),
                            "keys": key_states,
                        },
                    }
                )
            return sorted(support, key=lambda item: item["provider"])
        except Exception:
            return []

    def model_usage(
        self,
        *,
        range_name: str = "7d",
        query: str = "",
        sort: str = "calls",
        order: str = "desc",
        limit: int = 50,
        offset: int = 0,
        start: Any = None,
        end: Any = None,
        provider: str = "",
        client_format: str = "",
    ) -> Dict[str, Any]:
        payload = self._history.model_usage(
            range_name=range_name,
            query=query,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
            start=start,
            end=end,
            provider=provider,
            client_format=client_format,
        )
        if payload is None:
            return {
                "source": "disabled",
                "range": range_name,
                "start": start,
                "end": end,
                "provider": provider,
                "client_format": client_format,
                "total": 0,
                "limit": limit,
                "offset": offset,
                "summary": {"calls": 0, "total_tokens": 0, "cache_rate": 0.0, "cost_usd": 0.0},
                "items": [],
            }
        for item in payload.get("items") or []:
            current = self._current_model_support(str(item.get("client_model") or ""))
            item["current_support"] = current
            item["current_support_provider_count"] = sum(1 for entry in current if entry.get("enabled"))
        return payload

    def model_usage_detail(
        self,
        client_model: str,
        *,
        range_name: str = "7d",
        start: Any = None,
        end: Any = None,
        provider: str = "",
        client_format: str = "",
    ) -> Optional[Dict[str, Any]]:
        payload = self._history.model_usage_detail(
            client_model,
            range_name=range_name,
            start=start,
            end=end,
            provider=provider,
            client_format=client_format,
        )
        if payload is None:
            return None
        payload["current_support"] = self._current_model_support(client_model)
        return payload

    @staticmethod
    def _usage_statistics_filters(filters: Optional[Dict[str, Any]]) -> Dict[str, str]:
        source = filters or {}
        return {
            key: str(source.get(key) or "").strip()
            for key in ("model", "provider", "client_format", "upstream_format")
            if str(source.get(key) or "").strip()
        }

    def usage_statistics_summary(
        self,
        *,
        range_name: str = "7d",
        start: Any = None,
        end: Any = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self._history.usage_statistics_summary(
            range_name=range_name,
            start=start,
            end=end,
            filters=self._usage_statistics_filters(filters),
        )

    def usage_statistics_timeseries(
        self,
        *,
        range_name: str = "7d",
        start: Any = None,
        end: Any = None,
        filters: Optional[Dict[str, Any]] = None,
        resolution: str = "auto",
        metric: str = "tokens",
    ) -> Dict[str, Any]:
        return self._history.usage_statistics_timeseries(
            range_name=range_name,
            start=start,
            end=end,
            filters=self._usage_statistics_filters(filters),
            resolution=resolution,
            metric=metric,
        )

    def usage_statistics_breakdown(
        self,
        *,
        range_name: str = "7d",
        start: Any = None,
        end: Any = None,
        filters: Optional[Dict[str, Any]] = None,
        group_by: str = "model",
        sort: str = "requests",
        order: str = "desc",
        limit: int = 20,
        offset: int = 0,
    ) -> Dict[str, Any]:
        return self._history.usage_statistics_breakdown(
            range_name=range_name,
            start=start,
            end=end,
            filters=self._usage_statistics_filters(filters),
            group_by=group_by,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
        )

    def usage_statistics_dimensions(self) -> Dict[str, Any]:
        return self._history.usage_statistics_dimensions()

    def clear_usage_statistics(self) -> Dict[str, Any]:
        return self._history.clear_usage_statistics()

    def get_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        rid = str(request_id or "")
        if not rid:
            return None
        history = self._history.get_request(rid)
        if history is not None:
            return history
        now = time.time()
        with self._lock:
            active = self._active.get(rid)
            if active is not None:
                return enrich_request({
                    "state": "active",
                    "request_id": active.get("request_id"),
                    "client_format": active.get("client_format"),
                    "endpoint": active.get("endpoint"),
                    "model": active.get("model"),
                    "stream": bool(active.get("stream", False)),
                    "path": active.get("path", ""),
                    "duration_ms": int((now - float(active.get("started_at") or now)) * 1000),
                    "first_byte_ms": int(active.get("first_byte_ms") or 0),
                    "attempts": self._copy_value(list(active.get("attempts") or [])),
                    "routing_trace": (
                        active.get("_routing_trace").snapshot()
                        if active.get("_routing_trace") is not None
                        and callable(getattr(active.get("_routing_trace"), "snapshot", None))
                        else []
                    ),
                })
            for item in self._recent:
                if str(item.get("request_id") or "") == rid:
                    detail = self._copy_value(item)
                    detail["state"] = "finished"
                    return enrich_request(detail)
        return None

    def timeseries(self, *, bucket_s: int = 60, buckets: int = 30) -> Dict[str, Any]:
        try:
            bucket_s = max(1, int(bucket_s))
        except Exception:
            bucket_s = 60
        try:
            buckets = max(1, min(240, int(buckets)))
        except Exception:
            buckets = 30

        history = self._history.timeseries(bucket_s=bucket_s, buckets=buckets)
        if history is not None:
            return history

        now = int(time.time())
        end = ((now // bucket_s) + 1) * bucket_s
        start = end - bucket_s * buckets
        series = [self._new_bucket(start + i * bucket_s, bucket_s) for i in range(buckets)]

        with self._lock:
            recent = list(self._recent)  # Reference, don't copy

        for item in recent:
            finished_at = int(item.get("finished_at") or 0)
            if finished_at < start or finished_at >= end:
                continue
            idx = min(buckets - 1, max(0, (finished_at - start) // bucket_s))
            bucket = series[idx]
            status_code = int(item.get("status_code") or 0)
            bucket["requests"] += 1
            if status_code < 400:
                bucket["success"] += 1
            else:
                bucket["failed"] += 1
            self._inc_dict(bucket["by_client_format"], item.get("client_format") or "unknown")
            self._inc_dict(bucket["by_status"], str(status_code))
            self._inc_dict(bucket["by_model"], item.get("model") or "")
            duration_ms = max(0, int(item.get("duration_ms") or 0))
            bucket["duration_ms_count"] += 1
            bucket["duration_ms_total"] += duration_ms
            bucket["duration_ms_max"] = max(int(bucket.get("duration_ms_max") or 0), duration_ms)
            if bucket["duration_ms_min"] is None:
                bucket["duration_ms_min"] = duration_ms
            else:
                bucket["duration_ms_min"] = min(int(bucket["duration_ms_min"]), duration_ms)
            first_byte_ms = max(0, int(item.get("first_byte_ms") or 0))
            if first_byte_ms > 0:
                bucket["first_byte_ms_count"] += 1
                bucket["first_byte_ms_total"] += first_byte_ms
                bucket["first_byte_ms_max"] = max(int(bucket.get("first_byte_ms_max") or 0), first_byte_ms)
                if bucket["first_byte_ms_min"] is None:
                    bucket["first_byte_ms_min"] = first_byte_ms
                else:
                    bucket["first_byte_ms_min"] = min(int(bucket["first_byte_ms_min"]), first_byte_ms)
            usage_totals = normalize_usage(item.get("usage") or item)
            if has_usage(usage_totals):
                cost_usd = safe_float(item.get("cost_usd"))
                add_usage_totals(bucket["usage"], usage_totals, cost_usd=cost_usd)
                model_usage = bucket["by_model_usage"].setdefault(item.get("model") or "", empty_usage_with_cost())
                add_usage_totals(model_usage, usage_totals, cost_usd=cost_usd)
            for attempt in item.get("attempts") or []:
                self._inc_dict(bucket["by_provider_attempts"], attempt.get("provider") or "unknown")
                self._inc_dict(bucket["by_upstream_format_attempts"], attempt.get("upstream_format") or "unknown")
                self._inc_nested_attempt(bucket["by_provider"], attempt.get("provider") or "unknown", attempt)
                self._inc_nested_attempt(bucket["by_upstream_format"], attempt.get("upstream_format") or "unknown", attempt)
                if attempt.get("error_type"):
                    self._inc_dict(bucket["by_error_type"], attempt.get("error_type"))
                if attempt.get("reason"):
                    self._inc_dict(bucket["by_failure_reason"], attempt.get("reason"))
                if attempt.get("http_status") is not None:
                    self._inc_dict(bucket["by_attempt_http_status"], str(int(attempt.get("http_status") or 0)))

        for bucket in series:
            count = int(bucket.get("duration_ms_count") or 0)
            total = int(bucket.get("duration_ms_total") or 0)
            bucket["duration_ms_avg"] = int(round(total / count)) if count else 0
            if bucket["duration_ms_min"] is None:
                bucket["duration_ms_min"] = 0
            fb_count = int(bucket.get("first_byte_ms_count") or 0)
            fb_total = int(bucket.get("first_byte_ms_total") or 0)
            bucket["first_byte_ms_avg"] = int(round(fb_total / fb_count)) if fb_count else 0
            if bucket["first_byte_ms_min"] is None:
                bucket["first_byte_ms_min"] = 0

        return {
            "source": "memory",
            "bucket_s": bucket_s,
            "buckets": series,
        }

    @staticmethod
    def _inc_dict(d: Dict[str, int], key: str) -> None:
        d[str(key)] = int(d.get(str(key), 0)) + 1

    @classmethod
    def _inc_nested_attempt(cls, root: Dict[str, Any], key: str, attempt: Dict[str, Any]) -> None:
        entry = root.setdefault(
            str(key),
            {
                "attempts": 0,
                "success": 0,
                "failed": 0,
                "by_error_type": {},
                "by_failure_reason": {},
                "by_http_status": {},
                "usage": empty_usage_with_cost(),
            },
        )
        outcome = str(attempt.get("outcome") or "")
        entry["attempts"] += 1
        if outcome == "success":
            entry["success"] += 1
        else:
            entry["failed"] += 1
        if attempt.get("error_type"):
            cls._inc_dict(entry["by_error_type"], attempt.get("error_type"))
        if attempt.get("reason"):
            cls._inc_dict(entry["by_failure_reason"], attempt.get("reason"))
        if attempt.get("http_status") is not None:
            cls._inc_dict(entry["by_http_status"], str(int(attempt.get("http_status") or 0)))
        usage_totals = normalize_usage(attempt.get("usage") or attempt)
        if has_usage(usage_totals):
            add_usage_totals(entry["usage"], usage_totals, cost_usd=attempt.get("cost_usd"))

    @classmethod
    def _with_derived_counters(cls, counters: Dict[str, Any]) -> Dict[str, Any]:
        requests_total = int(counters.get("requests_total") or 0)
        requests_failed = int(counters.get("requests_failed") or 0)
        attempts_total = int(counters.get("attempts_total") or 0)
        attempts_failed = int(counters.get("attempts_failed") or 0)
        counters["request_failure_rate"] = (requests_failed / requests_total) if requests_total else 0.0
        counters["attempt_failure_rate"] = (attempts_failed / attempts_total) if attempts_total else 0.0

        by_provider = counters.get("by_provider") or {}
        for provider_stats in by_provider.values():
            attempts = int(provider_stats.get("attempts") or 0)
            failed = int(provider_stats.get("failed") or 0)
            provider_stats["failure_rate"] = (failed / attempts) if attempts else 0.0
        return counters

    @classmethod
    def _failure_summary_from_requests(cls, requests: Any) -> Dict[str, Any]:
        summary = {
            "failed_requests": 0,
            "requests_with_failed_attempts": 0,
            "failed_attempts": 0,
            "by_error_type": {},
            "by_failure_reason": {},
            "by_http_status": {},
            "by_provider": {},
            "by_upstream_format": {},
        }
        for item in requests or []:
            if int(item.get("status_code") or 0) >= 400:
                summary["failed_requests"] += 1
            request_has_failed_attempt = False
            for attempt in item.get("attempts") or []:
                if str(attempt.get("outcome") or "") == "success":
                    continue
                request_has_failed_attempt = True
                summary["failed_attempts"] += 1
                if attempt.get("error_type"):
                    cls._inc_dict(summary["by_error_type"], attempt.get("error_type"))
                if attempt.get("reason"):
                    cls._inc_dict(summary["by_failure_reason"], attempt.get("reason"))
                if attempt.get("http_status") is not None:
                    cls._inc_dict(summary["by_http_status"], str(int(attempt.get("http_status") or 0)))
                cls._inc_dict(summary["by_provider"], attempt.get("provider") or "unknown")
                cls._inc_dict(summary["by_upstream_format"], attempt.get("upstream_format") or "unknown")
            if request_has_failed_attempt:
                summary["requests_with_failed_attempts"] += 1
        return summary

    @classmethod
    def _summarize_request(cls, item: Dict[str, Any]) -> Dict[str, Any]:
        attempts = list(item.get("attempts") or [])
        providers = cls._unique_sorted(a.get("provider") for a in attempts)
        upstream_formats = cls._unique_sorted(a.get("upstream_format") for a in attempts)
        error_types = cls._unique_sorted(a.get("error_type") for a in attempts if a.get("error_type"))
        failure_reasons = cls._unique_sorted(a.get("reason") for a in attempts if a.get("reason"))
        http_statuses = cls._unique_sorted(str(a.get("http_status")) for a in attempts if a.get("http_status") is not None)
        outcomes = cls._unique_sorted(a.get("outcome") for a in attempts if a.get("outcome"))
        status_code = int(item.get("status_code") or 0)
        out = {
            "request_id": item.get("request_id"),
            "client_format": item.get("client_format", "unknown"),
            "endpoint": item.get("endpoint", "unknown"),
            "model": item.get("model", ""),
            "stream": bool(item.get("stream", False)),
            "path": item.get("path", ""),
            "status_code": status_code,
            "status": "success" if status_code < 400 else "failed",
            "duration_ms": int(item.get("duration_ms") or 0),
            "first_byte_ms": int(item.get("first_byte_ms") or 0),
            "finished_at": int(item.get("finished_at") or 0),
            "attempts_count": len(attempts),
            "providers": providers,
            "upstream_formats": upstream_formats,
            "error_types": error_types,
            "failure_reasons": failure_reasons,
            "attempt_http_statuses": http_statuses,
            "attempt_outcomes": outcomes,
        }
        usage_totals = normalize_usage(item.get("usage") or item)
        if has_usage(usage_totals):
            out["usage"] = usage_totals
            out["input_tokens"] = usage_totals["input_tokens"]
            out["output_tokens"] = usage_totals["output_tokens"]
            out["total_tokens"] = usage_totals["total_tokens"]
            out["cost_usd"] = round(safe_float(item.get("cost_usd")), 10)
        if item.get("error"):
            out["error"] = str(item.get("error"))[:500]
        out["routing_summary"] = enrich_request(item)["routing_summary"]
        return out

    @classmethod
    def _matches_request_filters(cls, item: Dict[str, Any], filters: Dict[str, Any]) -> bool:
        status = str(filters.get("status") or "").strip().lower()
        if status and str(item.get("status") or "").lower() != status:
            return False
        for key in ("client_format", "endpoint"):
            value = str(filters.get(key) or "").strip()
            if value and str(item.get(key) or "") != value:
                return False
        model = str(filters.get("model") or "").strip().lower()
        if model and model not in str(item.get("model") or "").lower():
            return False
        provider = str(filters.get("provider") or "").strip().lower()
        if provider and not any(provider in str(p).lower() for p in (item.get("providers") or [])):
            return False
        upstream_format = str(filters.get("upstream_format") or "").strip().lower()
        if upstream_format and not any(upstream_format in str(uf).lower() for uf in (item.get("upstream_formats") or [])):
            return False
        error_type = str(filters.get("error_type") or "").strip().lower()
        if error_type and not any(error_type in str(et).lower() for et in (item.get("error_types") or [])):
            return False
        failure_reason = str(filters.get("failure_reason") or filters.get("reason") or "").strip().lower()
        if failure_reason and not any(failure_reason in str(fr).lower() for fr in (item.get("failure_reasons") or [])):
            return False
        http_status = str(filters.get("http_status") or "").strip().lower()
        if http_status and not any(http_status in str(hs).lower() for hs in (item.get("attempt_http_statuses") or [])):
            return False
        request_status_code = str(filters.get("status_code") or "").strip()
        if request_status_code and request_status_code != str(item.get("status_code") or ""):
            return False
        return True

    @staticmethod
    def _unique_sorted(values: Any) -> list:
        seen = set()
        out = []
        for value in values:
            if not value:
                continue
            value = str(value)
            if value in seen:
                continue
            seen.add(value)
            out.append(value)
        return sorted(out)

    @staticmethod
    def _new_bucket(start: int, bucket_s: int) -> Dict[str, Any]:
        return {
            "start": int(start),
            "end": int(start + bucket_s),
            "requests": 0,
            "success": 0,
            "failed": 0,
            "duration_ms_count": 0,
            "duration_ms_total": 0,
            "duration_ms_avg": 0,
            "duration_ms_max": 0,
            "duration_ms_min": None,
            "first_byte_ms_count": 0,
            "first_byte_ms_total": 0,
            "first_byte_ms_avg": 0,
            "first_byte_ms_max": 0,
            "first_byte_ms_min": None,
            "by_client_format": {},
            "by_status": {},
            "by_model": {},
            "by_provider_attempts": {},
            "by_upstream_format_attempts": {},
            "by_provider": {},
            "by_upstream_format": {},
            "by_error_type": {},
            "by_failure_reason": {},
            "by_attempt_http_status": {},
            "usage": empty_usage_with_cost(),
            "by_model_usage": {},
        }

    @classmethod
    def _copy_value(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: cls._copy_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [cls._copy_value(v) for v in value]
        return value

    @staticmethod
    def _mask_secret(value: str, prefix: int = 6, suffix: int = 4) -> str:
        text = str(value or "")
        if not text:
            return ""
        if len(text) <= 4:
            return "*" * len(text)
        if len(text) <= prefix + suffix:
            return f"{text[:2]}**{text[-2:]}"
        return f"{text[:prefix]}**{text[-suffix:]}"

    @staticmethod
    def _hash_secret_short(value: str) -> str:
        text = str(value or "")
        if not text:
            return ""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
