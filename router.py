#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import random
import threading
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Generator, List, Optional, Tuple
from urllib.parse import quote

import model_registry
import scheduler_policy
from config_loader import join_base_url
from proxy_utils import key_fingerprint, key_proxy, key_value, resolve_proxy_url, resolve_upstream_proxy


PROVIDER_SELECT_MODES = ("priority_failover", "round_robin", "weighted_rr", "random", "auto")
FORMAT_PREFERENCE_MODES = ("priority_first", "native_first")


_UNSET_PROXY = object()


def _key_fingerprint(key_value_str: str) -> str:
    """Return a short SHA-256 digest of a key value for state matching.

    Only the first 16 hex chars are kept — enough to avoid collisions in any
    realistic key pool, while never exposing the raw secret on disk."""
    return key_fingerprint(key_value_str)


@dataclass(frozen=True, slots=True)
class Attempt:
    request_id: str
    attempt_no: int
    provider: str
    key_index: int
    key: str
    url: str
    headers: Dict[str, str]
    provider_model: str
    upstream_format: str
    proxy_url: Optional[str] = None
    canonical_model: str = ""
    compatibility_profile: str = "plain"
    key_fingerprint: str = ""
    created_at: float = field(default_factory=time.time)


GOOGLE_NATIVE_FORMAT = "google_generate"
_GOOGLE_GENERATE_ACTION = ":generateContent"
_GOOGLE_STREAM_ACTION = ":streamGenerateContent?alt=sse"


def _google_attempt_url(url: str, model: str, is_stream: bool) -> str:
    """Render the per-attempt Google REST URL.

    Google puts the model in the path (``/v1beta/models/{model}:generateContent``)
    and switches between unary and SSE streaming by endpoint action, not by a
    body field.  Provider paths may use the ``{model}`` placeholder; a plain
    API-base path gets the canonical suffix appended.
    """
    slug = str(model or "").strip()
    if slug.lower().startswith("models/"):
        slug = slug[len("models/"):]
    # The slug is client-influenced (unknown-model passthrough): quote it so
    # '?', '#', spaces and friends can never reshape the URL into a query or
    # path of their choosing. '.', '-', '_', '~' and '/' stay literal so real
    # model ids (gemini-2.0-flash, tunedModels/x) are unchanged.
    slug = quote(slug, safe="/")
    path = str(url or "")
    if "{model}" in path:
        path = path.replace("{model}", slug)
    elif _GOOGLE_GENERATE_ACTION not in path and ":streamGenerateContent" not in path:
        path = path.rstrip("/") + f"/models/{slug}{_GOOGLE_GENERATE_ACTION}"
    if is_stream:
        if ":streamGenerateContent" not in path:
            path = path.replace(_GOOGLE_GENERATE_ACTION, _GOOGLE_STREAM_ACTION)
    elif ":streamGenerateContent" in path:
        path = path.replace(_GOOGLE_STREAM_ACTION, _GOOGLE_GENERATE_ACTION)
        path = path.replace(":streamGenerateContent", _GOOGLE_GENERATE_ACTION)
    return path


@dataclass(frozen=True)
class _ProviderItem:
    name: str
    weight: int = 1
    priority: int = 0


@dataclass
class _KeyState:
    cooldown_until: float = 0.0
    disabled_until: float = 0.0
    fails: int = 0
    transient_fails: int = 0
    credential_fails: int = 0
    runtime_enabled: bool = True
    last_failure_at: float = 0.0

    def available(self, now: float) -> bool:
        return self.runtime_enabled and now >= self.cooldown_until and now >= self.disabled_until


@dataclass
class _ProviderState:
    cooldown_until: float = 0.0
    rr_key: int = 0
    runtime_enabled: bool = True
    last_failure_at: float = 0.0

    def available(self, now: float) -> bool:
        return self.runtime_enabled and now >= self.cooldown_until


@dataclass
class _CompatibilityState:
    cooldown_until: float = 0.0
    fails: int = 0

    def available(self, now: float) -> bool:
        return now >= self.cooldown_until


def _mask_key(key: str, prefix: int = 6, suffix: int = 2) -> str:
    if not key:
        return ""
    if len(key) <= prefix + suffix:
        return key
    return f"{key[:prefix]}**{key[-suffix:]}"


def _hash_key_short(key: str) -> str:
    return key_fingerprint(key)[:10]


def _record_trace(trace: Any, code: str, *, stage: str = "routing", owner: str = "", **details: Any) -> None:
    if trace is None:
        return
    record = getattr(trace, "record", None)
    if not callable(record):
        return
    record(code, stage=stage, owner=owner, **details)


def parse_retry_after_seconds(v: Optional[str]) -> Optional[int]:
    """解析 Retry-After（秒数字符串 或 HTTP-date）。解析失败返回 None。"""
    if not v:
        return None
    v = v.strip()
    if not v:
        return None
    # seconds
    if v.isdigit():
        try:
            return int(v)
        except Exception:
            return None
    # HTTP-date
    try:
        dt = parsedate_to_datetime(v)
        now = time.time()
        secs = int(dt.timestamp() - now)
        return max(0, secs)
    except Exception:
        return None


class UpstreamRouter:
    """
    负责：按模型选择 provider + key；维护 key/provider 冷却/禁用状态；提供 attempt 迭代器。

    设计原则：
    - 线程安全（HTTPServer 多线程）
    - attempt 的“可重试”边界由调用方控制（流式必须在写 SSE 前完成切换）
    """

    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        self._group_aliases = {}
        self._rebuild_group_aliases()
        self._groups = {
            p: {kid: g for g in c["key_groups"] for kid in g["key_ids"]}
            for p, c in (cfg.get("providers") or {}).items() if c.get("key_groups")
        }
        self._group_scores = {}
        self._lock = threading.Lock()

        self._rr_model: Dict[str, int] = {}
        self._providers_state: Dict[str, _ProviderState] = {}
        self._keys_state: Dict[Tuple[str, int], _KeyState] = {}
        self._compatibility_state: Dict[Tuple[str, str, str, str, str, str], _CompatibilityState] = {}
        self._attempt_static_cache: Dict[Tuple[str, str], Tuple[str, Dict[str, str], set, Tuple[str, ...], str, str]] = {}
        self._provider_support_cache: Dict[Tuple[int, str, str, bool], bool] = {}
        self._provider_model_candidates_cache: Dict[Tuple[int, str, str], Tuple[str, ...]] = {}
        self._key_candidate_cache: Dict[
            Tuple[int, str, str, str], Tuple[Tuple[int, str, str, bool], ...]
        ] = {}
        self._model_cache_version = model_registry.models_version()
        self._snapshot_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._state_version: int = 0
        self._routing_order_version: int = 0
        self._auto_order_version = 0
        self._provider_order_cache: Dict[tuple, list] = {}
        self._live_metrics: Dict[str, Dict[str, float]] = {}

        retry_cfg = self.cfg.get("retry") or {}
        self._compat_ladder = self._parse_ladder(
            retry_cfg.get("compatibility_failure_ladder_s"), [10, 60, 3600]
        )
        self._credential_ladder = self._parse_ladder(
            retry_cfg.get("credential_failure_ladder_s"), [3600, 21600, 86400]
        )
        raw_key_ladder = retry_cfg.get("key_failure_ladder_s")
        if raw_key_ladder is None:
            raw_key_ladder = retry_cfg.get("key_failure_ladder")
        self._key_ladder = self._parse_ladder(raw_key_ladder, [10, 60, 3600])

        self._provider_formats_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._proxy_cache: Dict[Tuple[str, int, str], Optional[str]] = {}
        for _prov in (self.cfg.get("providers") or {}):
            self._provider_formats_cache[str(_prov)] = self._compute_provider_formats(str(_prov))

        # Health scores for auto routing mode (updated externally via
        # update_health_scores()).
        self._health_scores: Dict[str, Any] = {}

        # Runtime overrides for hot-reload of priority/weight without
        # rebuilding the entire router.
        self._runtime_priorities: Dict[str, int] = {}
        self._runtime_weights: Dict[str, int] = {}
        # Temporary runtime top-priority pins: provider -> monotonic pin sequence.
        # Most recently pinned provider gets highest effective priority (rank #1),
        # earlier pinned providers rank #2, #3, ... above all non-pinned providers.
        # Purely in-memory (resets on process restart; preserved across hot reloads).
        self._pinned_top_order: Dict[str, int] = {}
        self._pinned_top_seq: int = 0
        self._top_priority_cache_ver: int = -1
        self._top_priority_cache: Tuple[Dict[str, int], Dict[str, int]] = ({}, {})

        self._init_states()
        self._snapshot_provider_metadata = self._build_snapshot_provider_metadata()

    # ---------------------------------------------------------------------
    # public
    # ---------------------------------------------------------------------
    @staticmethod
    def _parse_ladder(raw: Any, default: List[int]) -> List[int]:
        ladder: List[int] = []
        if isinstance(raw, list):
            for item in raw:
                try:
                    seconds = int(item)
                except Exception:
                    continue
                if seconds >= 0:
                    ladder.append(min(seconds, 86400))
        return ladder if ladder else list(default)

    def _snapshot_routing_state(
        self, now: Optional[float] = None
    ) -> Tuple[int, Dict[str, int], Dict[Tuple[str, int], Tuple[str, int]], set]:
        if now is None:
            now = time.time()
        unavail_providers: Dict[str, int] = {}
        unavail_keys: Dict[Tuple[str, int], Tuple[str, int]] = {}
        blocked_compat: set = set()
        with self._lock:
            state_ver = self._state_version
            for prov, ps in self._providers_state.items():
                if not ps.runtime_enabled or ps.cooldown_until > now:
                    rem = max(0, int(ps.cooldown_until - now)) if ps.cooldown_until > now else 0
                    unavail_providers[prov] = rem
            for k_id, ks in self._keys_state.items():
                if not ks.runtime_enabled or ks.disabled_until > now or ks.cooldown_until > now:
                    code = "key_disabled" if not ks.runtime_enabled or ks.disabled_until > now else "key_cooldown"
                    rem = max(0, int(max(ks.cooldown_until, ks.disabled_until) - now))
                    unavail_keys[k_id] = (code, rem)
            if self._compatibility_state:
                expired = []
                for ck, cs in self._compatibility_state.items():
                    if cs.available(now):
                        expired.append(ck)
                    else:
                        blocked_compat.add(ck)
                if expired:
                    for ck in expired:
                        self._compatibility_state.pop(ck, None)
                    self._invalidate_snapshot_locked()
                    state_ver = self._state_version
        return state_ver, unavail_providers, unavail_keys, blocked_compat

    def iter_attempts(
        self,
        canonical_model: str,
        is_stream: bool,
        request_id: str,
        client_headers: Optional[Dict[str, str]] = None,
        *,
        client_format: str = "chat_completions",
        allowed_upstream_formats: Optional[List[str]] = None,
        compatibility_profile: str = "plain",
        routing_trace: Any = None,
        allowed_providers: Optional[set] = None,
    ) -> Generator[Attempt, None, None]:
        """按 provider_select 选择 provider+key。

        默认 priority_failover 会先固定高优先级 provider，并在同一 provider 内按配置顺序选择 key；
        key 不做成功请求负载轮换，只在当前优先 key 不可用或本次请求已尝试过时回退到后续 key。
        round_robin/weighted_rr/random 保留跨 provider 分散流量的旧行为。

        client_headers: 客户端原始请求头，用于按 provider 配置透传特定 header。
        client_format: 客户端需要的目标格式，用于优先选择同格式上游。
        allowed_upstream_formats: 当前调用链已经支持的上游格式集合。
        allowed_providers: 客户端密钥限定的供应商集合；非空时先剔除其它
        provider 的候选，因此限定供应商不可用会直接无候选，不会跨供应商故障转移。"""
        self._refresh_model_caches()
        max_attempts = int((self.cfg.get("routing") or {}).get("max_attempts", 6))

        mode = self._provider_select_mode(canonical_model)
        provider_order = None
        order_cache_key = None
        if mode in ("priority_failover", "auto"):
            allowed_tup = tuple(allowed_upstream_formats) if allowed_upstream_formats is not None else ()
            live_bucket = int(time.time() // 15) if (mode == "auto" and self._live_metrics) else 0
            order_cache_key = (
                self._model_cache_version,
                self._routing_order_version,
                self._auto_order_version if mode == "auto" else 0,
                canonical_model,
                client_format,
                allowed_tup,
                live_bucket,
            )
            provider_order = self._provider_order_cache.get(order_cache_key)

        if provider_order is None:
            provider_formats = self._select_provider_attempts(
                canonical_model,
                request_id=request_id,
                client_format=client_format,
                allowed_upstream_formats=allowed_upstream_formats,
            )
            provider_order = []
            index = 0
            n_pf = len(provider_formats)
            while index < n_pf:
                provider, upstream_format = provider_formats[index]
                slot_count = 1
                while (
                    index + slot_count < n_pf
                    and provider_formats[index + slot_count] == (provider, upstream_format)
                ):
                    slot_count += 1
                for provider_model in self._provider_model_candidates(provider, canonical_model, _refresh=False):
                    provider_order.extend(
                        [(provider, upstream_format, provider_model)] * slot_count
                    )
                index += slot_count
            if order_cache_key is not None:
                if len(self._provider_order_cache) >= 1024:
                    self._provider_order_cache.clear()
                self._provider_order_cache[order_cache_key] = provider_order

        # Client keys scoped to one provider must not fail over to another one:
        # drop those candidates before any attempt/key selection happens.
        if allowed_providers is not None:
            provider_order = [c for c in provider_order if c[0] in allowed_providers]

        attempt_no = 0
        prov_count = len(provider_order)
        if prov_count == 0:
            return

        # Ensure max_attempts is at least as large as the total number of
        # provider+key candidates, so every provider gets a chance before
        # giving up.  max_attempts is a safety cap for retries, not a limit
        # that prevents trying all available providers.
        max_attempts = max(max_attempts, prov_count)

        current_prov_idx = 0
        scan_no = 0
        max_scans = max_attempts * max(1, prov_count) * 2
        seen_candidates = set()
        group_orders = {}
        stalled_scans = 0
        compat_profile_str = str(compatibility_profile or "plain")
        snap_ver, unavail_providers, unavail_keys, blocked_compat = self._snapshot_routing_state()

        while attempt_no < max_attempts and scan_no < max_scans:
            if snap_ver != self._state_version:
                snap_ver, unavail_providers, unavail_keys, blocked_compat = self._snapshot_routing_state()
            # 如果当前 provider 索引超出范围，重新开始一轮
            if current_prov_idx >= prov_count:
                current_prov_idx = 0

            provider, upstream_format, provider_model = provider_order[current_prov_idx]
            scan_no += 1
            sel = self._select_key_from_snapshot(
                provider,
                upstream_format=upstream_format,
                provider_model=provider_model,
                canonical_model=canonical_model,
                seen_candidates=seen_candidates,
                routing_trace=routing_trace,
                unavail_providers=unavail_providers,
                unavail_keys=unavail_keys,
                group_orders=group_orders,
            )
            if sel is None:
                # If the provider still has an available key, every available
                # candidate for this provider/format was already tried in this
                # client request. Move on without cooling the provider.
                has_avail = False
                if provider not in unavail_providers:
                    keys = ((self.cfg.get("providers") or {}).get(provider) or {}).get("keys") or []
                    for i, key in enumerate(keys):
                        if (provider, i) not in unavail_keys and key_value(key):
                            has_avail = True
                            break
                if not has_avail:
                    # provider 无可用 key → 冷却 provider，切换到下一个
                    self._cooldown_provider(provider, reason="no_key")
                current_prov_idx += 1
                stalled_scans += 1
                if stalled_scans >= prov_count:
                    break
                continue

            key_index, key, key_fingerprint = sel
            stalled_scans = 0
            candidate_id = (provider, key_index, provider_model, upstream_format)
            if candidate_id in seen_candidates:
                if routing_trace is not None:
                    _record_trace(
                        routing_trace,
                        "duplicate_candidate",
                        provider=provider,
                        key_index=key_index,
                        key_id=key_fingerprint[:10],
                        canonical_model=canonical_model,
                        provider_model=provider_model,
                        upstream_format=upstream_format,
                    )
                current_prov_idx += 1
                continue

            if blocked_compat:
                compat_key = (
                    str(provider),
                    str(key_fingerprint),
                    str(canonical_model or ""),
                    str(provider_model or ""),
                    str(upstream_format or "chat_completions"),
                    compat_profile_str,
                )
                if compat_key in blocked_compat:
                    seen_candidates.add(candidate_id)
                    if routing_trace is not None:
                        _record_trace(
                            routing_trace,
                            "compatibility_circuit",
                            provider=provider,
                            key_index=key_index,
                            key_id=key_fingerprint[:10],
                            key_masked=_mask_key(key),
                            canonical_model=canonical_model,
                            provider_model=provider_model,
                            upstream_format=upstream_format,
                            compatibility_profile=compatibility_profile,
                        )
                    current_prov_idx += 1
                    continue

            seen_candidates.add(candidate_id)
            attempt_no += 1
            url, headers, resolved_model, proxy_url = self._build_attempt_details(
                provider,
                canonical_model,
                key,
                key_index=key_index,
                upstream_format=upstream_format,
                client_headers=client_headers,
                provider_model=provider_model,
                is_stream=is_stream,
            )
            if routing_trace is not None:
                group_info = self._groups.get(provider, {}).get(key_fingerprint[:10]) or {}
                _record_trace(
                    routing_trace,
                    "selected",
                    provider=provider,
                    key_index=key_index,
                    key_id=key_fingerprint[:10],
                    key_masked=_mask_key(key),
                    canonical_model=canonical_model,
                    provider_model=resolved_model,
                    upstream_format=upstream_format,
                    attempt_no=attempt_no,
                    **({"key_group": group_info.get("name", ""), "key_group_id": group_info.get("id", "")} if group_info.get("name") else {}),
                )

            yield Attempt(
                request_id=request_id,
                attempt_no=attempt_no,
                provider=provider,
                key_index=key_index,
                key=key,
                url=url,
                headers=headers,
                provider_model=resolved_model,
                upstream_format=upstream_format,
                proxy_url=proxy_url,
                canonical_model=canonical_model,
                compatibility_profile=compat_profile_str,
                key_fingerprint=key_fingerprint,
            )
            current_prov_idx += 1

    def report_success(self, attempt: Attempt, *, latency_ms: Optional[float] = None) -> None:
        now = time.time()
        attempt_started_at = float(getattr(attempt, "created_at", 0.0) or 0.0)
        with self._lock:
            ks = self._keys_state.get((attempt.provider, attempt.key_index))
            if ks:
                stale_key_success = bool(
                    not ks.available(now)
                    and ks.last_failure_at > 0
                    and attempt_started_at > 0
                    and attempt_started_at < ks.last_failure_at
                )
                if not stale_key_success:
                    ks.cooldown_until = 0.0
                    ks.disabled_until = 0.0
                    ks.fails = 0
                    ks.transient_fails = 0
                    ks.credential_fails = 0
            ps = self._providers_state.get(attempt.provider)
            if ps:
                stale_provider_success = bool(
                    not ps.available(now)
                    and ps.last_failure_at > 0
                    and attempt_started_at > 0
                    and attempt_started_at < ps.last_failure_at
                )
                if not stale_provider_success:
                    ps.cooldown_until = 0.0
            self._compatibility_state.pop(self._compatibility_key(attempt), None)
            lm = self._live_metrics.get(attempt.provider)
            previous = self._live_penalty(lm, now)
            if lm is None:
                lm = {"ewma_ttfb_ms": 0.0, "ewma_err": 0.0, "samples": 0.0, "updated_at": now}
                self._live_metrics[attempt.provider] = lm
            lm["ewma_err"] = 0.7 * lm["ewma_err"]
            if latency_ms is not None and latency_ms > 0:
                lat_f = float(latency_ms)
                lm["ewma_ttfb_ms"] = lat_f if lm["ewma_ttfb_ms"] <= 0.0 else (0.7 * lm["ewma_ttfb_ms"] + 0.3 * lat_f)
            lm["samples"] += 1.0
            lm["updated_at"] = now
            if previous != self._live_penalty(lm, now):
                self._auto_order_version += 1
            self._invalidate_snapshot_locked()
        # 成功不需要额外行为
        _ = now

    def report_failure(
        self,
        attempt: Attempt,
        *,
        error_type: str,
        http_status: Optional[int] = None,
        retry_after_s: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        error_type: key_invalid | rate_limited | server_error | network_error | client_error | provider_compat | empty_visible_output | unknown
        """
        now = time.time()
        if error_type in ("client_error", "provider_compat", "empty_visible_output", "probe_first_event_timeout"):
            with self._lock:
                key = self._compatibility_key(attempt)
                state = self._compatibility_state.setdefault(key, _CompatibilityState())
                state.fails += 1
                if error_type == "probe_first_event_timeout":
                    # Probe-originated "stream opened but no first event".
                    # Flat cooldown on purpose: probes re-test continuously,
                    # so the next probe either refreshes the circuit (still
                    # slow) or clears it via report_success — escalating to
                    # the hour-long ladder would poison routing for
                    # slow-but-healthy models with no upside.
                    cooldown_s = scheduler_policy.PROBE_FIRST_EVENT_CIRCUIT_S
                else:
                    cooldown_s = self._compatibility_ladder_seconds(state.fails)
                state.cooldown_until = max(
                    state.cooldown_until,
                    now + cooldown_s,
                )
                self._prune_compatibility_locked(now)
                self._invalidate_snapshot_locked()
            return {
                "scope": "compatibility",
                "action": "circuit_open",
                "cooldown_s": cooldown_s,
                "provider": attempt.provider,
                "key_id": _hash_key_short(attempt.key),
                "canonical_model": attempt.canonical_model or attempt.provider_model,
                "provider_model": attempt.provider_model,
                "upstream_format": attempt.upstream_format,
                "compatibility_profile": attempt.compatibility_profile,
                "failure_count": state.fails,
            }

        failure_policy = scheduler_policy.failure_policy_for_error_type(
            self.cfg,
            error_type,
            retry_after_s=retry_after_s,
        )
        cooldown_scope = str(failure_policy.get("cooldown_scope") or "key")
        cooldown_s = int(failure_policy.get("cooldown_s") or 0)
        disable_key = bool(failure_policy.get("disables_key", False))
        provider_cooldown_s = int(failure_policy.get("provider_cooldown_s") or 0)
        transient_key_failure = error_type in ("server_error", "network_error", "first_event_timeout", "unknown") and cooldown_scope in ("key", "key_provider")

        # Model/schema client errors are request-specific, not key-health failures.
        # Unless an operator explicitly overrides the policy, do not mutate the
        # shared key state and accidentally suppress unrelated models.
        if error_type in ("client_error", "provider_compat", "empty_visible_output") and cooldown_scope == "none":
            return

        # Operator override: this provider must stay eligible after failures.
        # Counters keep incrementing so health scores, statistics and the audit
        # trail stay truthful; only the eligibility timers are suppressed.
        # Credential failures (401/402) deliberately keep their ladder: a dead
        # key is not "cooling down", and retrying it forever would waste an
        # attempt on every request.
        skip_cooldown = bool(
            ((self.cfg.get("providers") or {}).get(attempt.provider) or {}).get("skip_cooldown")
        )
        credential_failure = error_type in ("key_invalid", "quota_or_balance") and cooldown_scope in ("key", "key_provider")

        with self._lock:
            ks = self._keys_state.setdefault((attempt.provider, attempt.key_index), _KeyState())
            ks.fails += 1
            if credential_failure:
                ks.credential_fails = int(getattr(ks, "credential_fails", 0)) + 1
                cooldown_s, ladder_disable = self._credential_failure_ladder_decision(ks.credential_fails)
                disable_key = bool(error_type == "key_invalid" and ladder_disable)
            if transient_key_failure and not disable_key:
                ks.transient_fails = int(getattr(ks, "transient_fails", 0)) + 1
                cooldown_s, disable_key = self._key_failure_ladder_decision(ks.transient_fails, cooldown_s)

            suppressed = skip_cooldown and not credential_failure
            if suppressed:
                cooldown_s = 0
                disable_key = False
                provider_cooldown_s = 0

            until = now + max(0, cooldown_s)
            if disable_key:
                ks.disabled_until = max(ks.disabled_until, until)
                ks.last_failure_at = max(ks.last_failure_at, now)
            elif not suppressed:
                ks.cooldown_until = max(ks.cooldown_until, until)
                if cooldown_s > 0:
                    ks.last_failure_at = max(ks.last_failure_at, now)

            # 429 is usually key/quota scoped. Do not cool down the whole provider,
            # otherwise providers with multiple keys will never get a chance to rotate.
            if provider_cooldown_s > 0 and http_status not in (400, 401, 403):
                ps = self._providers_state.setdefault(attempt.provider, _ProviderState())
                ps.cooldown_until = max(ps.cooldown_until, now + provider_cooldown_s)
                ps.last_failure_at = max(ps.last_failure_at, now)
            if error_type in ("server_error", "network_error", "first_event_timeout", "unknown", "rate_limited", "quota_or_balance"):
                lm = self._live_metrics.get(attempt.provider)
                previous = self._live_penalty(lm, now)
                if lm is None:
                    lm = {"ewma_ttfb_ms": 0.0, "ewma_err": 0.0, "samples": 0.0, "updated_at": now}
                    self._live_metrics[attempt.provider] = lm
                lm["ewma_err"] = 0.7 * lm["ewma_err"] + 0.3
                lm["samples"] += 1.0
                lm["updated_at"] = now
                if previous != self._live_penalty(lm, now):
                    self._auto_order_version += 1
            self._invalidate_snapshot_locked()
        return {
            "scope": cooldown_scope,
            "action": "disabled" if disable_key else ("cooldown" if cooldown_s > 0 else "observed"),
            "cooldown_s": max(0, cooldown_s),
            "provider_cooldown_s": max(0, provider_cooldown_s),
            "provider": attempt.provider,
            "key_id": _hash_key_short(attempt.key),
            "key_index": attempt.key_index,
            "disables_key": disable_key,
            "failure_count": ks.fails,
        }

    def _compatibility_key(self, attempt: Attempt) -> Tuple[str, str, str, str, str, str]:
        return (
            str(attempt.provider),
            str(attempt.key_fingerprint or _key_fingerprint(attempt.key)),
            str(attempt.canonical_model or attempt.provider_model or ""),
            str(attempt.provider_model or ""),
            str(attempt.upstream_format or "chat_completions"),
            str(attempt.compatibility_profile or "plain"),
        )

    def _compatibility_available(
        self,
        provider: str,
        key_fingerprint: str,
        canonical_model: str,
        provider_model: str,
        upstream_format: str,
        profile: str,
    ) -> bool:
        key = (
            str(provider), str(key_fingerprint), str(canonical_model or ""),
            str(provider_model or ""),
            str(upstream_format or "chat_completions"), str(profile or "plain"),
        )
        now = time.time()
        with self._lock:
            state = self._compatibility_state.get(key)
            if state is not None and state.available(now):
                self._compatibility_state.pop(key, None)
                self._invalidate_snapshot_locked()
                return True
            return state is None

    def _compatibility_ladder_seconds(self, fail_count: int) -> int:
        ladder = self._compat_ladder
        return ladder[min(max(1, fail_count), len(ladder)) - 1]

    def _credential_failure_ladder_decision(self, fail_count: int) -> Tuple[int, bool]:
        ladder = self._credential_ladder
        if fail_count <= len(ladder):
            return ladder[fail_count - 1], False
        return ladder[-1], True

    def _key_failure_ladder_decision(self, fail_count: int, fallback_cooldown_s: int) -> Tuple[int, bool]:
        """Return (cooldown seconds, disables_key) for retryable key-local failures.

        The default ladder is intentionally key-scoped: 10s -> 60s -> 3600s -> disabled.
        Other providers are only a per-request fallback; later requests can return to the
        high-priority provider once one of its keys becomes available again.
        """
        ladder = self._key_ladder
        if fail_count <= len(ladder):
            return max(ladder[fail_count - 1], int(fallback_cooldown_s or 0)), False
        return max(int(fallback_cooldown_s or ladder[-1] or 3600), 3600), True

    def first_healthy_provider(self) -> Optional[str]:
        """用于 /v1/models：选择一个当前可用 provider。"""
        providers = list((self.cfg.get("providers") or {}).keys())
        now = time.time()
        with self._lock:
            for p in providers:
                pcfg = (self.cfg.get("providers") or {}).get(p) or {}
                if not pcfg.get("enabled", True):
                    continue
                ps = self._providers_state.get(p)
                if ps and not ps.available(now):
                    continue
                keys = (pcfg.get("keys") or [])
                for i, _k in enumerate(keys):
                    ks = self._keys_state.get((p, i))
                    if ks is None or ks.available(now):
                        return p
        return None

    def first_healthy_key(self, provider: str) -> Optional[str]:
        """返回某个 provider 当前可用的一把 key（用于 /v1/models 等非关键路径）。"""
        now = time.time()
        pcfg = (self.cfg.get("providers") or {}).get(provider) or {}
        keys = pcfg.get("keys") or []
        if not keys:
            return None
        with self._lock:
            for i, k in enumerate(keys):
                ks = self._keys_state.get((provider, i))
                if ks is None or ks.available(now):
                    return key_value(k)
        return None

    def first_healthy_key_entry(self, provider: str) -> Optional[Tuple[int, Any]]:
        """Return the first available key config entry without exposing it externally."""
        now = time.time()
        pcfg = (self.cfg.get("providers") or {}).get(provider) or {}
        keys = pcfg.get("keys") or []
        if not keys:
            return None
        with self._lock:
            for i, k in enumerate(keys):
                ks = self._keys_state.get((provider, i))
                if ks is None or ks.available(now):
                    return i, k
        return None

    def masked_key(self, key: str) -> str:
        mask_cfg = (self.cfg.get("observability") or {}).get("log_key_mask") or {}
        try:
            prefix = int(mask_cfg.get("prefix", 6))
            suffix = int(mask_cfg.get("suffix", 2))
        except Exception:
            prefix, suffix = 6, 2
        return _mask_key(key, prefix=prefix, suffix=suffix)

    def key_id(self, key: str) -> str:
        """用于日志/统计：返回短 hash（不依赖截断长度）。"""
        return _hash_key_short(key)

    def set_provider_enabled(self, provider: str, enabled: bool) -> bool:
        providers_cfg = self.cfg.get("providers") or {}
        if provider not in providers_cfg:
            return False
        with self._lock:
            ps = self._providers_state.setdefault(provider, _ProviderState())
            ps.runtime_enabled = bool(enabled)
            if enabled:
                ps.cooldown_until = 0.0
            self._invalidate_snapshot_locked()
        return True

    def clear_provider_cooldown(self, provider: str) -> bool:
        providers_cfg = self.cfg.get("providers") or {}
        if provider not in providers_cfg:
            return False
        with self._lock:
            ps = self._providers_state.setdefault(provider, _ProviderState())
            ps.cooldown_until = 0.0
            ps.last_failure_at = 0.0
            # Operator-facing "restore routing" action. Card cooldown state is
            # usually key-derived, so reset every key of this provider too:
            # cooldowns, credential disables and failure counters.
            # runtime_enabled flags are deliberately kept — they are operator
            # toggles (the enable/disable button), not failure state.
            for idx in range(len(providers_cfg[provider].get("keys") or [])):
                ks = self._keys_state.setdefault((provider, idx), _KeyState())
                ks.cooldown_until = 0.0
                ks.disabled_until = 0.0
                ks.fails = 0
                ks.transient_fails = 0
                ks.credential_fails = 0
                ks.last_failure_at = 0.0
            # Also clear any compatibility circuits for this provider so that
            # the dashboard "clear cooldown" action fully restores routing.
            to_remove = [
                key for key in self._compatibility_state
                if key[0] == provider
            ]
            for key in to_remove:
                self._compatibility_state.pop(key, None)
            self._invalidate_snapshot_locked()
        return True

    def clear_compatibility_circuits(
        self,
        provider: Optional[str] = None,
        key_index: Optional[int] = None,
    ) -> int:
        """Clear format-compatibility circuits.

        If *provider* is None, clears all circuits.  If *key_index* is also
        given, clears only circuits whose key fingerprint matches that key.

        Returns the number of circuits removed.
        """
        providers_cfg = self.cfg.get("providers") or {}
        key_hint: Optional[str] = None
        if provider is not None and key_index is not None:
            pcfg = providers_cfg.get(provider)
            if not pcfg:
                return 0
            keys = pcfg.get("keys") or []
            if key_index < 0 or key_index >= len(keys):
                return 0
            key_hint = _key_fingerprint(key_value(keys[key_index]) or "")

        removed = 0
        with self._lock:
            to_remove = []
            for key, state in self._compatibility_state.items():
                if state.cooldown_until <= time.time():
                    continue
                if provider is not None and key[0] != provider:
                    continue
                if key_hint is not None and key[1] != key_hint:
                    continue
                to_remove.append(key)
            for key in to_remove:
                self._compatibility_state.pop(key, None)
                removed += 1
            if removed:
                self._invalidate_snapshot_locked()
        return removed

    def set_key_enabled(self, provider: str, key_index: int, enabled: bool) -> bool:
        providers_cfg = self.cfg.get("providers") or {}
        pcfg = providers_cfg.get(provider)
        if not pcfg:
            return False
        keys = pcfg.get("keys") or []
        if key_index < 0 or key_index >= len(keys):
            return False
        with self._lock:
            ks = self._keys_state.setdefault((provider, key_index), _KeyState())
            ks.runtime_enabled = bool(enabled)
            if enabled:
                ks.cooldown_until = 0.0
                ks.disabled_until = 0.0
            self._invalidate_snapshot_locked()
        return True

    def is_provider_runtime_enabled(self, provider: str) -> bool:
        ps = self._providers_state.get(str(provider))
        return True if ps is None else bool(ps.runtime_enabled)

    def runtime_enabled_key_indices(self, provider: str) -> Optional[List[int]]:
        """Return indices of keys with runtime_enabled=True, or None if no keys configured."""
        keys = ((self.cfg.get("providers") or {}).get(str(provider)) or {}).get("keys") or []
        if not keys:
            return None
        out: List[int] = []
        for idx in range(len(keys)):
            ks = self._keys_state.get((str(provider), idx))
            if ks is None or ks.runtime_enabled:
                out.append(idx)
        return out

    def clear_key_state(self, provider: str, key_index: Optional[int] = None) -> bool:
        providers_cfg = self.cfg.get("providers") or {}
        pcfg = providers_cfg.get(provider)
        if not pcfg:
            return False
        keys = pcfg.get("keys") or []
        if key_index is not None and (key_index < 0 or key_index >= len(keys)):
            return False

        indexes = range(len(keys)) if key_index is None else [key_index]
        with self._lock:
            for idx in indexes:
                ks = self._keys_state.setdefault((provider, idx), _KeyState())
                ks.cooldown_until = 0.0
                ks.disabled_until = 0.0
                ks.fails = 0
                ks.transient_fails = 0
                ks.credential_fails = 0
                ks.last_failure_at = 0.0
            # Also clear compatibility circuits for the affected key(s) so that
            # the dashboard "clear key state" action fully restores routing.
            target_hints = {
                _key_fingerprint(key_value(keys[idx]) or "")
                for idx in indexes
                if 0 <= idx < len(keys)
            }
            to_remove = [
                key for key in self._compatibility_state
                if key[0] == provider and key[1] in target_hints
            ]
            for key in to_remove:
                self._compatibility_state.pop(key, None)
            self._invalidate_snapshot_locked()
        return True

    def _invalidate_snapshot_locked(self) -> None:
        self._snapshot_cache = None
        self._state_version += 1

    def _prune_compatibility_locked(self, now: float) -> None:
        expired = [
            key
            for key, state in self._compatibility_state.items()
            if len(key) != 6 or state.cooldown_until <= now
        ]
        for key in expired:
            self._compatibility_state.pop(key, None)

        try:
            limit = max(
                100,
                min(100_000, int((self.cfg.get("routing") or {}).get("compatibility_state_limit", 10_000))),
            )
        except (TypeError, ValueError):
            limit = 10_000
        overflow = len(self._compatibility_state) - limit
        if overflow > 0:
            oldest = sorted(
                self._compatibility_state,
                key=lambda key: self._compatibility_state[key].cooldown_until,
            )[:overflow]
            for key in oldest:
                self._compatibility_state.pop(key, None)

    def _build_snapshot_provider_metadata(self) -> Dict[str, Dict[str, Any]]:
        providers: Dict[str, Dict[str, Any]] = {}
        for provider, pcfg in (self.cfg.get("providers") or {}).items():
            key_metadata = []
            for index, key in enumerate((pcfg or {}).get("keys") or []):
                raw_key = key_value(key)
                key_metadata.append(
                    {
                        "index": index,
                        "key_id": _hash_key_short(raw_key),
                        "masked": _mask_key(raw_key),
                        "proxy": resolve_proxy_url(key_proxy(key)) or "",
                    }
                )
            providers[str(provider)] = {
                "config_enabled": bool((pcfg or {}).get("enabled", True)),
                "configured_priority": int((pcfg or {}).get("priority", 0) or 0),
                "formats": self._provider_formats(str(provider)),
                "keys": key_metadata,
            }
        return providers

    def snapshot(self) -> Dict[str, Any]:
        """Return provider/key runtime state without exposing raw API keys."""
        now = time.time()
        monotonic_now = time.monotonic()
        with self._lock:
            if self._snapshot_cache is not None:
                cache_until, cached = self._snapshot_cache
                if monotonic_now < cache_until:
                    return cached
            self._prune_compatibility_locked(now)
            providers: Dict[str, Any] = {}
            for provider, metadata in self._snapshot_provider_metadata.items():
                ps = self._providers_state.get(provider)
                keys = []
                provider_hard_failure = False
                for key_metadata in metadata["keys"]:
                    idx = int(key_metadata["index"])
                    ks = self._keys_state.get((provider, idx))
                    key_available = bool(ks is None or ks.available(now))
                    cooldown_remaining_s = max(0, int(((ks.cooldown_until if ks else 0.0) - now)))
                    disabled_remaining_s = max(0, int(((ks.disabled_until if ks else 0.0) - now)))
                    key_failed = bool(ks and (ks.fails > 0 or ks.transient_fails > 0))
                    if disabled_remaining_s > 0 or (ks and not ks.runtime_enabled):
                        provider_hard_failure = True
                    keys.append(
                        {
                            **key_metadata,
                            "available": key_available,
                            "runtime_enabled": bool(ks.runtime_enabled if ks else True),
                            "cooldown_remaining_s": cooldown_remaining_s,
                            "disabled_remaining_s": disabled_remaining_s,
                            "fails": int(ks.fails if ks else 0),
                            "transient_fails": int(getattr(ks, "transient_fails", 0) if ks else 0),
                            "credential_fails": int(getattr(ks, "credential_fails", 0) if ks else 0),
                            "has_failure": key_failed,
                        }
                    )
                config_enabled = bool(metadata["config_enabled"])
                runtime_enabled = bool(ps.runtime_enabled if ps else True)
                provider_state_available = bool(ps is None or ps.available(now))
                available_key_count = sum(1 for item in keys if item.get("available"))
                provider_hard_failure = provider_hard_failure or any(item.get("disabled_remaining_s", 0) > 0 for item in keys)
                top_prios, top_ranks = self._top_priority_maps()
                providers[provider] = {
                    "enabled": config_enabled and runtime_enabled,
                    "config_enabled": config_enabled,
                    "runtime_enabled": runtime_enabled,
                    "available": config_enabled and runtime_enabled and provider_state_available and available_key_count > 0,
                    "has_hard_failure": provider_hard_failure,
                    "cooldown_remaining_s": max(0, int(((ps.cooldown_until if ps else 0.0) - now))),
                    "key_count": len(keys),
                    "available_key_count": available_key_count,
                    "keys": keys,
                    "formats": metadata["formats"],
                    "priority": self._provider_priority(provider),
                    "configured_priority": int(metadata["configured_priority"]),
                    "priority_override_active": (provider in self._runtime_priorities) or (provider in top_prios),
                    "top_priority_active": provider in top_prios,
                    "top_priority_rank": top_ranks.get(provider),
                }
            compatibility_entries = []
            compat_counts: Dict[str, int] = {}
            for key, state in self._compatibility_state.items():
                if state.cooldown_until <= now or len(key) != 6:
                    continue
                provider, key_hint, canonical_model, provider_model, upstream_format, profile = key
                compat_counts[provider] = compat_counts.get(provider, 0) + 1
                compatibility_entries.append(
                    {
                        "provider": provider,
                        "key_id": str(key_hint)[:10],
                        "canonical_model": canonical_model,
                        "provider_model": provider_model,
                        "upstream_format": upstream_format,
                        "compatibility_profile": profile,
                        "fails": int(state.fails),
                        "cooldown_remaining_s": max(0, int(state.cooldown_until - now)),
                    }
                )
            for provider, item in providers.items():
                item["compatibility_circuit_count"] = compat_counts.get(provider, 0)
            active_compatibility = [entry["cooldown_remaining_s"] for entry in compatibility_entries]
            result = {
                "providers": providers,
                "compatibility_circuits": {
                    "active": len(active_compatibility),
                    "nearest_recovery_s": int(min(active_compatibility)) if active_compatibility else 0,
                    "entries": compatibility_entries,
                },
            }
            self._snapshot_cache = (monotonic_now + 0.75, result)
            return result

    def model_routing_overview(self, canonical_model: str, provider_names: List[str]) -> Dict[str, Any]:
        """Describe effective routing order and availability for one model.

        For each provider in *provider_names* the entry reports the effective
        priority (model-route override > runtime override > provider config,
        plus the auto-mode health penalty when active) and the current runtime
        availability (provider enabled/cooldown, per-key cooldown/disable and
        model-disable switches). Raw API keys are never exposed.
        """
        now = time.time()
        routes = (self.cfg.get("models") or {}).get("routes") or {}
        route = routes.get(canonical_model) or {}
        route_providers: Dict[str, Dict[str, Any]] = {}
        if isinstance(route, dict):
            for order, it in enumerate(route.get("providers") or []):
                if isinstance(it, str):
                    route_providers[str(it)] = {"order": order, "priority": None}
                elif isinstance(it, dict) and it.get("name"):
                    route_providers[str(it["name"])] = {
                        "order": order,
                        "priority": it.get("priority") if "priority" in it else None,
                    }
        provider_select = self._provider_select_mode(canonical_model)
        auto_active = provider_select == "auto"
        providers_cfg = self.cfg.get("providers") or {}
        provider_capabilities = (self.cfg.get("models") or {}).get("provider_model_capabilities") or {}

        runtime_states: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            for name in provider_names:
                name = str(name)
                keys = (providers_cfg.get(name) or {}).get("keys") or []
                ps = self._providers_state.get(name)
                available_keys = 0
                for index in range(len(keys)):
                    ks = self._keys_state.get((name, index))
                    if ks is None or ks.available(now):
                        available_keys += 1
                runtime_states[name] = {
                    "runtime_enabled": bool(ps.runtime_enabled if ps else True),
                    "provider_available": bool(ps is None or ps.available(now)),
                    "cooldown_remaining_s": max(0, int((ps.cooldown_until if ps else 0.0) - now)),
                    "key_count": len(keys),
                    "available_key_count": available_keys,
                }

        top_prios, _top_ranks = self._top_priority_maps()
        entries: Dict[str, Dict[str, Any]] = {}
        for name in provider_names:
            name = str(name)
            pcfg = providers_cfg.get(name) or {}
            rt = runtime_states.get(name) or {}
            route_entry = route_providers.get(name)
            route_priority = route_entry.get("priority") if route_entry else None
            runtime_priority = self._runtime_priorities.get(name)
            if name in top_prios:
                base_priority = int(top_prios[name])
                priority_source = "top_priority"
            elif route_priority is not None:
                base_priority = self._provider_priority(name, route_priority)
                priority_source = "model_route"
            elif runtime_priority is not None:
                base_priority = int(runtime_priority)
                priority_source = "runtime_override"
            else:
                base_priority = self._provider_priority(name)
                priority_source = "provider"
            effective_priority = self._auto_adjusted_priority(name, base_priority) if auto_active else base_priority
            caps = provider_capabilities.get(name)
            canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
            model_disabled = bool(
                model_registry.provider_model_request_disabled(
                    self.cfg, name, canonical_model, canonical_map
                )
            )
            config_enabled = bool(pcfg.get("enabled", True))
            reasons = []
            if not config_enabled:
                reasons.append("provider_disabled")
            if not rt.get("runtime_enabled", True):
                reasons.append("provider_runtime_disabled")
            if model_disabled:
                reasons.append("model_disabled")
            if config_enabled and rt.get("runtime_enabled", True) and not rt.get("provider_available", True):
                reasons.append("provider_cooldown")
            if not rt.get("key_count", 0):
                reasons.append("no_keys")
            elif not rt.get("available_key_count", 0):
                reasons.append("no_available_keys")
            entries[name] = {
                "available": not reasons,
                "unavailable_reasons": reasons,
                "effective_priority": int(effective_priority),
                "base_priority": int(base_priority),
                "priority_source": priority_source,
                "auto_adjusted": bool(auto_active and effective_priority != base_priority),
                "in_model_route": route_entry is not None,
                "route_order": int(route_entry["order"]) if route_entry else None,
                "cooldown_remaining_s": int(rt.get("cooldown_remaining_s", 0)),
                "key_count": int(rt.get("key_count", 0)),
                "available_key_count": int(rt.get("available_key_count", 0)),
            }
        return {
            "provider_select": provider_select,
            "auto_routing": auto_active,
            "format_preference": self._format_preference(canonical_model),
            "has_model_route": bool(route_providers),
            "providers": entries,
        }

    # ---------------------------------------------------------------------
    # internal
    # ---------------------------------------------------------------------
    def _provider_supports_with_cache(
        self, provider: str, model: str, manual_filter_active: bool, *, _refresh: bool = True
    ) -> bool:
        """Cache discovery-derived support until the model registry version changes."""
        if _refresh:
            self._refresh_model_caches()
        cache_key = (
            self._model_cache_version,
            str(provider),
            str(model),
            bool(manual_filter_active),
        )
        if cache_key in self._provider_support_cache:
            return self._provider_support_cache[cache_key]
        supported = model_registry.provider_supports_model(
            self.cfg,
            provider,
            model,
            manual_filter_active=manual_filter_active,
        )
        if len(self._provider_support_cache) >= 4096:
            self._provider_support_cache.clear()
        self._provider_support_cache[cache_key] = bool(supported)
        return bool(supported)

    def _rebuild_group_aliases(self) -> None:
        table = model_registry.resolve_group_alias_table(self.cfg)
        providers_cfg = self.cfg.get("providers") or {}
        group_cache: Dict[str, Dict[str, Any]] = {}
        key_count_cache: Dict[Tuple[str, frozenset], int] = {}
        aliases = {}
        for alias, provider, raw, ids, gid, _src in table["entries"]:
            if alias in aliases:
                raise ValueError("ambiguous group alias")
            if provider not in group_cache:
                pcfg = providers_cfg.get(provider) or {}
                group_cache[provider] = {
                    str(g["id"]): g
                    for g in (pcfg.get("key_groups") or [])
                    if isinstance(g, dict) and g.get("id")
                }
            key_ids = frozenset(ids)
            count_key = (provider, key_ids)
            if count_key not in key_count_cache:
                keys = (providers_cfg.get(provider) or {}).get("keys") or []
                key_count_cache[count_key] = sum(
                    _hash_key_short(key_value(key)) in key_ids for key in keys
                )
            aliases[alias] = (
                provider,
                raw,
                key_ids,
                gid,
                group_cache[provider].get(gid),
                key_count_cache[count_key],
            )
        self._group_aliases = aliases

    def _provider_model_candidates(
        self, provider: str, canonical_model: str, *, _refresh: bool = True
    ) -> Tuple[str, ...]:
        if _refresh:
            self._refresh_model_caches()
        cache_key = (self._model_cache_version, str(provider), str(canonical_model))
        cached = self._provider_model_candidates_cache.get(cache_key)
        if cached is not None:
            return cached
        alias = self._group_aliases.get(canonical_model)
        if alias:
            candidates: Tuple[str, ...] = (alias[1],) if provider == alias[0] else ()
        elif model_registry.default_hidden(self.cfg, provider, canonical_model):
            candidates = ()
        else:
            candidates = tuple(
                model_registry.resolve_provider_model_candidates(
                    self.cfg, provider, canonical_model
                )
            )
        if len(self._provider_model_candidates_cache) >= 4096:
            self._provider_model_candidates_cache.clear()
        self._provider_model_candidates_cache[cache_key] = candidates
        return candidates

    def _prepared_key_candidates(
        self,
        provider: str,
        canonical_model: str,
        provider_model: str,
        *,
        _refresh: bool = True,
    ) -> Tuple[Tuple[int, str, str, bool], ...]:
        if _refresh:
            self._refresh_model_caches()
        cache_key = (
            self._model_cache_version,
            str(provider),
            str(canonical_model),
            str(provider_model),
        )
        cached = self._key_candidate_cache.get(cache_key)
        if cached is not None:
            return cached
        keys = ((self.cfg.get("providers") or {}).get(provider) or {}).get("keys") or []
        alias = self._group_aliases.get(canonical_model)
        prov_groups = self._groups.get(provider)
        prepared_list = []
        for index, key_entry in enumerate(keys):
            raw_k = key_value(key_entry)
            fp = _key_fingerprint(raw_k)
            if alias and fp[:10] not in alias[2]:
                continue
            supported = model_registry.key_supports_provider_model(
                self.cfg, provider, index, canonical_model, provider_model
            ) is not False
            if supported and not alias and prov_groups:
                grp = prov_groups.get(fp[:10])
                if grp and model_registry.group_excludes_default(self.cfg, provider, grp["id"], provider_model):
                    supported = False
            prepared_list.append((index, raw_k, fp, supported))
        prepared = tuple(prepared_list)
        if len(self._key_candidate_cache) >= 4096:
            self._key_candidate_cache.clear()
        self._key_candidate_cache[cache_key] = prepared
        return prepared

    def _refresh_model_caches(self) -> None:
        version = model_registry.models_version()
        if version == self._model_cache_version:
            return
        self._model_cache_version = version
        self._provider_support_cache.clear()
        self._provider_model_candidates_cache.clear()
        self._key_candidate_cache.clear()
        self._rebuild_group_aliases()
    
    def _clear_provider_support_cache(self) -> None:
        self._provider_support_cache.clear()
        self._provider_model_candidates_cache.clear()
        self._key_candidate_cache.clear()
        self._model_cache_version = model_registry.models_version()

    def _init_states(self) -> None:
        with self._lock:
            for p, pcfg in (self.cfg.get("providers") or {}).items():
                self._providers_state.setdefault(p, _ProviderState())
                keys = pcfg.get("keys") or []
                for i in range(len(keys)):
                    self._keys_state.setdefault((p, i), _KeyState())

    def migrate_state_from(self, old_router: "UpstreamRouter") -> None:
        """从旧 router 迁移仍存在于新 CONFIG 的 provider/key 运行状态。

        热加载配置时调用：保留冷却/失败计数等运行时状态，仅丢弃已删除的
        provider 或 key。

        Key 状态按 **key 值** 匹配而非按索引，这样在删除/插入中间 key 时
        不会发生状态错位（例如删除 key[0] 后 key[1] 变成 key[0]，
        旧 key[0] 的冷却状态不会错误嫁接到 key[1] 上）。"""
        if old_router is None:
            return
        providers_cfg = self.cfg.get("providers") or {}
        with old_router._lock:
            old_providers = dict(old_router._providers_state)
            old_keys = dict(old_router._keys_state)
            old_compatibility = dict(old_router._compatibility_state)
            old_rr = dict(old_router._rr_model)
            old_providers_cfg = old_router.cfg.get("providers") or {}
            old_runtime_priorities = dict(old_router._runtime_priorities)
            old_runtime_weights = dict(old_router._runtime_weights)
            old_pinned_top_order = dict(getattr(old_router, "_pinned_top_order", {}))
            old_pinned_top_seq = int(getattr(old_router, "_pinned_top_seq", 0) or 0)
            old_health_scores = dict(old_router._health_scores)
            old_live_metrics = {
                str(p): dict(m)
                for p, m in getattr(old_router, "_live_metrics", {}).items()
                if isinstance(m, dict)
            }
        with self._lock:
            for p, ps in old_providers.items():
                if p in providers_cfg:
                    self._providers_state[p] = ps
            for (p, old_idx), ks in old_keys.items():
                if p not in providers_cfg:
                    continue
                old_keys_list = (old_providers_cfg.get(p) or {}).get("keys") or []
                if old_idx < 0 or old_idx >= len(old_keys_list):
                    continue
                old_key_value = key_value(old_keys_list[old_idx])
                if not old_key_value:
                    continue
                new_keys_list = (providers_cfg.get(p) or {}).get("keys") or []
                for new_idx, new_key_entry in enumerate(new_keys_list):
                    if key_value(new_key_entry) == old_key_value:
                        self._keys_state[(p, new_idx)] = ks
                        break
            for key, state in old_compatibility.items():
                if len(key) != 6:
                    continue
                provider, key_hint, canonical_model, provider_model, upstream_format, _profile = key
                if provider not in providers_cfg:
                    continue
                current_key_hints = {
                    _key_fingerprint(key_value(entry))
                    for entry in ((providers_cfg.get(provider) or {}).get("keys") or [])
                    if key_value(entry)
                }
                if key_hint not in current_key_hints:
                    continue
                current_models = model_registry.resolve_provider_model_candidates(
                    self.cfg, provider, canonical_model
                )
                if provider_model not in current_models:
                    continue
                format_entry = self._provider_formats(provider).get(upstream_format) or {}
                if not isinstance(format_entry, dict) or not format_entry.get("enabled", False):
                    continue
                self._compatibility_state[key] = state
            self._rr_model.update(old_rr)
            # Preserve runtime overrides and health scores across config reloads.
            self._runtime_priorities.update(old_runtime_priorities)
            self._runtime_weights.update(old_runtime_weights)
            for p, seq in old_pinned_top_order.items():
                if p in providers_cfg:
                    self._pinned_top_order[p] = seq
            self._pinned_top_seq = max(self._pinned_top_seq, old_pinned_top_seq)
            self._health_scores = old_health_scores
            for p, m in old_live_metrics.items():
                if p in providers_cfg:
                    self._live_metrics[p] = m
            self._routing_order_version += 1
            self._prune_compatibility_locked(time.time())
            self._invalidate_snapshot_locked()

    def dump_state(self) -> Dict[str, Any]:
        """序列化可持久化的运行时状态（不含原始 key 值）。

        每个 key 条目附带 ``key_hint`` —— key 值的 SHA-256 摘要前 16 位，
        用于 ``load_state`` 在 key 列表重排后按值匹配而非按索引。"""
        now = time.time()
        providers_cfg = self.cfg.get("providers") or {}
        with self._lock:
            self._prune_compatibility_locked(now)
            providers = {}
            for p, ps in self._providers_state.items():
                providers[p] = {
                    "cooldown_remaining_s": max(0.0, ps.cooldown_until - now),
                    "runtime_enabled": ps.runtime_enabled,
                }
            keys = {}
            for (p, i), ks in self._keys_state.items():
                kv = ""
                keys_list = (providers_cfg.get(p) or {}).get("keys") or []
                if 0 <= i < len(keys_list):
                    kv = key_value(keys_list[i]) or ""
                keys[f"{p}\x00{i}"] = {
                    "key_hint": _key_fingerprint(kv),
                    "cooldown_remaining_s": max(0.0, ks.cooldown_until - now),
                    "disabled_remaining_s": max(0.0, ks.disabled_until - now),
                    "fails": ks.fails,
                    "transient_fails": int(getattr(ks, "transient_fails", 0)),
                    "credential_fails": int(getattr(ks, "credential_fails", 0)),
                    "runtime_enabled": ks.runtime_enabled,
                }
            compatibility = {
                "\x00".join(key): {
                    "cooldown_remaining_s": max(0.0, state.cooldown_until - now),
                    "fails": state.fails,
                }
                for key, state in self._compatibility_state.items()
            }
            return {
                "saved_at": now,
                "providers": providers,
                "keys": keys,
                "compatibility": compatibility,
                "rr_model": dict(self._rr_model),
            }

    def load_state(self, state: Dict[str, Any]) -> None:
        """从 dump_state 结果恢复运行时状态，忽略不在当前 config 中的条目。"""
        if not isinstance(state, dict):
            return
        providers_cfg = self.cfg.get("providers") or {}
        now = time.time()
        saved_at = float(state.get("saved_at") or now)
        age = max(0.0, now - saved_at)

        with self._lock:
            for p, entry in (state.get("providers") or {}).items():
                if p not in providers_cfg:
                    continue
                ps = self._providers_state.setdefault(p, _ProviderState())
                remaining = max(0.0, float(entry.get("cooldown_remaining_s") or 0) - age)
                if remaining > 0:
                    ps.cooldown_until = now + remaining
                ps.runtime_enabled = bool(entry.get("runtime_enabled", True))

            for composite_key, entry in (state.get("keys") or {}).items():
                parts = composite_key.split("\x00", 1)
                if len(parts) != 2:
                    continue
                p, i_str = parts
                try:
                    i = int(i_str)
                except ValueError:
                    continue
                if p not in providers_cfg:
                    continue
                new_keys_list = (providers_cfg.get(p) or {}).get("keys") or []
                key_count = len(new_keys_list)
                # Prefer matching by key fingerprint so that state survives
                # key-list reordering (e.g. deleting a middle key then restart).
                # Fall back to the raw index for old state files without a hint.
                hint = str(entry.get("key_hint") or "")
                target_idx: Optional[int] = None
                if hint:
                    for idx, k_entry in enumerate(new_keys_list):
                        if _key_fingerprint(key_value(k_entry) or "") == hint:
                            target_idx = idx
                            break
                if target_idx is None and 0 <= i < key_count:
                    target_idx = i
                if target_idx is None:
                    continue
                ks = self._keys_state.setdefault((p, target_idx), _KeyState())
                cooldown_rem = max(0.0, float(entry.get("cooldown_remaining_s") or 0) - age)
                disabled_rem = max(0.0, float(entry.get("disabled_remaining_s") or 0) - age)
                if cooldown_rem > 0:
                    ks.cooldown_until = now + cooldown_rem
                if disabled_rem > 0:
                    ks.disabled_until = now + disabled_rem
                ks.fails = int(entry.get("fails") or 0)
                ks.transient_fails = int(entry.get("transient_fails") or 0)
                ks.credential_fails = int(entry.get("credential_fails") or 0)
                ks.runtime_enabled = bool(entry.get("runtime_enabled", True))

            for composite_key, entry in (state.get("compatibility") or {}).items():
                parts = composite_key.split("\x00")
                # Four-part entries predate key/raw-model circuit identity.
                # They cannot be migrated safely after a mapping or key change.
                if len(parts) != 6 or parts[0] not in providers_cfg:
                    continue
                provider, key_hint, canonical_model, provider_model, upstream_format, _profile = parts
                current_key_hints = {
                    _key_fingerprint(key_value(key_entry))
                    for key_entry in ((providers_cfg.get(provider) or {}).get("keys") or [])
                    if key_value(key_entry)
                }
                if key_hint not in current_key_hints:
                    continue
                if provider_model not in model_registry.resolve_provider_model_candidates(
                    self.cfg, provider, canonical_model
                ):
                    continue
                format_entry = self._provider_formats(provider).get(upstream_format) or {}
                if not isinstance(format_entry, dict) or not format_entry.get("enabled", False):
                    continue
                remaining = max(0.0, float(entry.get("cooldown_remaining_s") or 0) - age)
                compat = self._compatibility_state.setdefault(tuple(parts), _CompatibilityState())
                compat.fails = int(entry.get("fails") or 0)
                if remaining > 0:
                    compat.cooldown_until = now + remaining

            for model, idx in (state.get("rr_model") or {}).items():
                try:
                    self._rr_model[model] = int(idx)
                except Exception:
                    pass
            self._prune_compatibility_locked(now)
            self._invalidate_snapshot_locked()

    def _cooldown_provider(self, provider: str, reason: str) -> None:
        _ = reason
        with self._lock:
            ps = self._providers_state.setdefault(provider, _ProviderState())
            ps.cooldown_until = max(ps.cooldown_until, time.time() + 2.0)
            self._invalidate_snapshot_locked()

    def update_health_scores(self, scores: Dict[str, Any]) -> None:
        """Store the latest provider health scores for auto routing mode.

        Called externally (e.g. from the admin status endpoint or a
        background loop) with the output of
        ``ProxyObservability.provider_health_scores()``.
        """
        with self._lock:
            old = self._health_scores.get("providers") or {}
            new = (scores or {}).get("providers") or {}
            self._health_scores = scores or {}
            if any(self._score_penalty(old.get(p)) != self._score_penalty(new.get(p))
                   for p in old.keys() | new.keys()):
                self._auto_order_version += 1

    def update_provider_priority(self, provider: str, priority: int) -> None:
        """Hot-update a single provider's priority without rebuilding Router.
        The override takes effect immediately for subsequent ``iter_attempts``
        calls and persists until cleared with ``clear_runtime_overrides`` or
        process restart. Manually setting a priority exits temporary top-priority
        pinning for that provider.
        """
        with self._lock:
            key = str(provider)
            self._pinned_top_order.pop(key, None)
            self._runtime_priorities[key] = int(priority)
            self._routing_order_version += 1
            self._invalidate_snapshot_locked()

    def set_provider_top_priority(self, provider: str, enabled: bool) -> Dict[str, Any]:
        """Temporarily pin or unpin a provider to the highest effective priority.

        Multiple providers may be pinned simultaneously: the most recently
        pinned provider receives rank #1 (highest), the previous one rank #2,
        and so on, always ahead of all non-pinned providers and explicit model
        route priorities. Turning the pin off restores the provider's default
        configured priority.
        """
        key = str(provider)
        with self._lock:
            if enabled:
                self._pinned_top_seq += 1
                self._pinned_top_order[key] = self._pinned_top_seq
            else:
                self._pinned_top_order.pop(key, None)
                self._runtime_priorities.pop(key, None)
            self._routing_order_version += 1
            self._invalidate_snapshot_locked()
            top_prios, top_ranks = self._top_priority_maps()
            pcfg = (self.cfg.get("providers") or {}).get(key) or {}
            try:
                configured = int(pcfg.get("priority", 0) or 0)
            except Exception:
                configured = 0
            return {
                "provider": key,
                "top_priority": key in top_prios,
                "top_priority_rank": top_ranks.get(key),
                "priority": self._provider_priority(key),
                "configured_priority": configured,
            }

    def update_provider_weight(self, provider: str, weight: int) -> None:
        """Hot-update a single provider's weight (used in weighted_rr mode)."""
        with self._lock:
            self._runtime_weights[str(provider)] = max(1, int(weight))
            self._routing_order_version += 1
            self._invalidate_snapshot_locked()

    def clear_runtime_overrides(self, provider: Optional[str] = None) -> None:
        """Clear runtime priority/weight/top-priority overrides.

        If *provider* is given, only that provider's overrides are cleared.
        Otherwise all overrides are removed.
        """
        with self._lock:
            if provider is None:
                self._runtime_priorities.clear()
                self._runtime_weights.clear()
                self._pinned_top_order.clear()
            else:
                key = str(provider)
                self._runtime_priorities.pop(key, None)
                self._runtime_weights.pop(key, None)
                self._pinned_top_order.pop(key, None)
            self._routing_order_version += 1
            self._invalidate_snapshot_locked()

    def _top_priority_maps(self) -> Tuple[Dict[str, int], Dict[str, int]]:
        """Return (effective_priority_by_provider, rank_by_provider) for pinned providers.

        Cached by ``_routing_order_version`` for O(1) hot-path lookups.
        """
        if not self._pinned_top_order:
            return {}, {}
        ver = self._routing_order_version
        if self._top_priority_cache_ver == ver:
            return self._top_priority_cache
        pinned_snapshot = dict(self._pinned_top_order)
        if not pinned_snapshot:
            return {}, {}
        max_base = 0
        providers_cfg = self.cfg.get("providers") or {}
        for _name, pcfg in providers_cfg.items():
            try:
                val = int((pcfg or {}).get("priority", 0) or 0)
                if val > max_base:
                    max_base = val
            except Exception:
                pass
        for _name, val in dict(self._runtime_priorities).items():
            try:
                iv = int(val)
                if iv > max_base:
                    max_base = iv
            except Exception:
                pass
        routes = (self.cfg.get("models") or {}).get("routes") or {}
        if isinstance(routes, dict):
            for route in routes.values():
                if not isinstance(route, dict):
                    continue
                for entry in (route.get("providers") or []):
                    if isinstance(entry, dict) and entry.get("priority") is not None:
                        try:
                            iv = int(entry.get("priority"))
                            if iv > max_base:
                                max_base = iv
                        except Exception:
                            pass
        # Sort ascending by pin sequence: oldest pinned gets +100, newest gets +N*100.
        # 100-point gap exceeds the maximum auto health/EWMA penalty (45 points),
        # guaranteeing LIFO ordering even under degraded health in auto mode.
        ordered = sorted(pinned_snapshot.items(), key=lambda kv: kv[1])
        total = len(ordered)
        prio_map: Dict[str, int] = {}
        rank_map: Dict[str, int] = {}
        for idx, (name, _seq) in enumerate(ordered):
            prio_map[name] = max_base + (idx + 1) * 100
            rank_map[name] = total - idx
        result = (prio_map, rank_map)
        self._top_priority_cache = result
        self._top_priority_cache_ver = ver
        return result

    def _auto_adjusted_priority(self, provider: str, base_priority: int) -> int:
        """Adjust provider priority based on health scores and live inline EWMA.

        Penalty tiers:
        - score >= 75 → no penalty (healthy)
        - score 50–74 → −5  (minor degradation)
        - score 25–49 → −10 (significant degradation)
        - score < 25  → −20 (severe degradation)
        Plus immediate inline EWMA demotion when recent requests fail or stall.
        """
        score_data = (self._health_scores.get("providers") or {}).get(provider)
        return base_priority - self._score_penalty(score_data) - self._live_penalty(
            self._live_metrics.get(provider), time.time()
        )

    @staticmethod
    def _score_penalty(data):
        if not isinstance(data, dict) or data.get("score") in (None, ""):
            return 0
        score = int(data["score"])
        return 20 if score < 25 else 10 if score < 50 else 5 if score < 75 else 0

    @staticmethod
    def _live_penalty(lm, now):
        if not lm or lm["samples"] < 2 or now - lm["updated_at"] >= 300:
            return 0
        error, latency = lm["ewma_err"], lm["ewma_ttfb_ms"]
        return (15 if error >= 0.5 else 8 if error >= 0.35 else 0) + (
            10 if latency >= 8000 else 5 if latency >= 5000 else 0
        )

    def _provider_priority(self, provider: str, override: Optional[Any] = None) -> int:
        top_prios, _top_ranks = self._top_priority_maps()
        tp = top_prios.get(provider)
        if tp is not None:
            return tp
        if override is not None:
            try:
                return int(override)
            except Exception:
                return 0
        rp = self._runtime_priorities.get(provider)
        if rp is not None:
            return rp
        pcfg = (self.cfg.get("providers") or {}).get(provider) or {}
        try:
            return int(pcfg.get("priority", 0) or 0)
        except Exception:
            return 0

    def _provider_weight(self, provider: str, config_weight: int = 1) -> int:
        """Return the effective weight, honouring runtime overrides."""
        rw = self._runtime_weights.get(provider)
        if rw is not None:
            return max(1, rw)
        return max(1, config_weight)

    def _manual_filter_active(self, canonical_model: str, provider_items: List[_ProviderItem]) -> bool:
        if not canonical_model:
            return False
        providers_cfg = self.cfg.get("providers") or {}
        models_cfg = self.cfg.get("models") or {}
        provider_capabilities = models_cfg.get("provider_model_capabilities") or {}
        assume_unknown_global = bool(models_cfg.get("assume_supports_unknown_models", True))
        for item in provider_items:
            n = item.name
            pcfg = providers_cfg.get(n) or {}
            if not pcfg or not pcfg.get("enabled", True):
                continue
            cap = provider_capabilities.get(n)
            if isinstance(cap, dict) and cap.get("status") == "ok":
                return True
            if not bool(pcfg.get("assume_supports_unknown_models", assume_unknown_global)):
                return True
        return False

    def _select_provider_items(self, canonical_model: str, *, include_runtime: bool = True) -> List[_ProviderItem]:
        routes = (self.cfg.get("models") or {}).get("routes") or {}
        route = routes.get(canonical_model) or {}
        providers_cfg = (self.cfg.get("providers") or {})

        provider_items: List[_ProviderItem] = []
        route_provider_names = set()
        if isinstance(route, dict) and route.get("providers"):
            for it in route.get("providers") or []:
                if isinstance(it, str):
                    name = str(it)
                    provider_items.append(_ProviderItem(name=name, weight=1, priority=self._provider_priority(name)))
                    route_provider_names.add(name)
                elif isinstance(it, dict) and it.get("name"):
                    name = str(it["name"])
                    provider_items.append(
                        _ProviderItem(
                            name=name,
                            weight=int(it.get("weight", 1) or 1),
                            priority=self._provider_priority(name, it.get("priority") if "priority" in it else None),
                        )
                    )
                    route_provider_names.add(name)
            for name, pcfg in providers_cfg.items():
                if name in route_provider_names:
                    continue
                if not (pcfg or {}).get("enabled", True):
                    continue
                if model_registry.provider_has_declared_model(self.cfg, str(name), canonical_model):
                    provider_items.append(
                        _ProviderItem(name=str(name), weight=1, priority=self._provider_priority(str(name)))
                    )
        else:
            for name in (self.cfg.get("routing", {}).get("default_provider_pool") or []):
                provider_items.append(_ProviderItem(name=str(name), weight=1, priority=self._provider_priority(str(name))))
            seen = {item.name for item in provider_items}
            for name, pcfg in providers_cfg.items():
                if name in seen:
                    continue
                if not (pcfg or {}).get("enabled", True):
                    continue
                provider_items.append(_ProviderItem(name=str(name), weight=1, priority=self._provider_priority(str(name))))
                seen.add(str(name))

        models_cfg = self.cfg.get("models") or {}
        provider_capabilities = models_cfg.get("provider_model_capabilities") or {}

        auto_filter_active = self._manual_filter_active(canonical_model, provider_items)

        supported = []
        for item in provider_items:
            name = item.name
            pcfg = providers_cfg.get(name) or {}
            if not pcfg or not pcfg.get("enabled", True):
                continue
            if name in route_provider_names:
                caps = provider_capabilities.get(name)
                canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
                if model_registry.provider_model_request_disabled(
                    self.cfg, name, canonical_model, canonical_map
                ):
                    continue
            elif not self._provider_supports_with_cache(name, canonical_model, auto_filter_active):
                continue
            supported.append(_ProviderItem(name=name, weight=max(1, item.weight), priority=item.priority))

        if include_runtime:
            now = time.time()
            with self._lock:
                filtered = []
                for item in supported:
                    ps = self._providers_state.get(item.name)
                    if ps and not ps.available(now):
                        continue
                    filtered.append(item)
        else:
            filtered = supported

        if not filtered:
            if auto_filter_active:
                # 模型确实没有任何供应商支持 → 返回空，让上层报明确错误
                return []
            # provider_model_map 还没填充（首次启动）→ 回退到全部 enabled providers
            filtered = [
                _ProviderItem(name=item.name, weight=max(1, item.weight), priority=item.priority)
                for item in provider_items
                if (providers_cfg.get(item.name) or {}).get("enabled", True)
            ]

        return filtered

    def _format_preference(self, canonical_model: str) -> str:
        """Return the format preference policy for a route.

        priority_first (default): provider priority decides global order;
        same-format (native) providers only win ties against fallback-format
        providers at equal priority. native_first: legacy behavior where all
        native providers precede all fallback providers regardless of priority.
        Per-model override via models.routes.{model}.format_preference wins
        over the global routing.format_preference setting.
        """
        routes = (self.cfg.get("models") or {}).get("routes") or {}
        route = routes.get(canonical_model) or {}
        mode = ""
        if isinstance(route, dict):
            mode = str(route.get("format_preference") or "").strip()
        if not mode:
            mode = str((self.cfg.get("routing") or {}).get("format_preference") or "priority_first").strip()
        if mode not in FORMAT_PREFERENCE_MODES:
            return "priority_first"
        return mode

    def _select_provider_attempts(
        self,
        canonical_model: str,
        *,
        request_id: str,
        client_format: str,
        allowed_upstream_formats: Optional[List[str]],
        mutate_rotation: bool = True,
    ) -> List[Tuple[str, str]]:
        self._refresh_model_caches()
        allowed = [str(f) for f in (allowed_upstream_formats or [client_format or "chat_completions"]) if str(f)]
        if not allowed:
            allowed = ["chat_completions"]

        client_format = str(client_format or allowed[0])
        if client_format in allowed:
            format_order = [client_format] + [f for f in allowed if f != client_format]
        else:
            format_order = allowed

        alias = self._group_aliases.get(canonical_model)
        if alias:
            provider, raw, _ids, _gid, group, count = alias
            pcfg = self.cfg["providers"][provider]
            caps = ((self.cfg.get("models") or {}).get("provider_model_capabilities") or {}).get(provider) or {}
            if (not pcfg.get("enabled", True)
                    or model_registry.provider_model_id_disabled(self.cfg, provider, raw, caps.get("canonical_map"))
                    or model_registry.provider_model_disabled(self.cfg, provider, canonical_model)
                    or model_registry.group_model_disabled(group, canonical_model, raw, caps.get("canonical_map"))):
                return []
            return [(provider, fmt) for fmt in self._supported_formats(provider, format_order) for _ in range(count)]
        provider_items = self._select_provider_items(canonical_model)
        provider_select = self._provider_select_mode(canonical_model)

        # In auto mode, adjust priorities based on health scores, then fall
        # through to priority_failover ordering.
        auto_active = provider_select == "auto"
        if auto_active:
            provider_select = "priority_failover"

        native: List[Tuple[str, int, int, str]] = []
        fallback: List[Tuple[str, int, int, str]] = []

        for item in provider_items:
            provider = item.name
            priority = item.priority
            if auto_active:
                priority = self._auto_adjusted_priority(provider, priority)
            weight = self._provider_weight(provider, item.weight)
            for upstream_format in self._supported_formats(provider, format_order):
                item_tuple = (provider, weight, priority, upstream_format)
                if upstream_format == client_format:
                    native.append(item_tuple)
                else:
                    fallback.append(item_tuple)

        # priority_first: provider priority decides global order; native wins
        # only as a tiebreaker at equal priority. native_first: legacy behavior,
        # all native providers precede all fallback providers.
        if (
            self._format_preference(canonical_model) == "priority_first"
            and provider_select == "priority_failover"
            and native
            and fallback
        ):
            # Tag each candidate with is_native (0 native, 1 fallback) for the
            # tiebreaker, then sort once across both pools.
            tagged = [(name, w, prio, fmt, 0) for (name, w, prio, fmt) in native]
            tagged += [(name, w, prio, fmt, 1) for (name, w, prio, fmt) in fallback]
            ordered = sorted(enumerate(tagged), key=lambda entry: (-entry[1][2], entry[1][4], entry[0]))
            providers_cfg = self.cfg.get("providers") or {}
            selected: List[Tuple[str, str]] = []
            for _idx, (name, _w, _priority, upstream_format, _native_flag) in ordered:
                keys = (providers_cfg.get(name) or {}).get("keys") or []
                selected.extend([(name, upstream_format)] * max(1, len(keys)))
            return selected

        selected = []
        if self._pinned_top_order and self._format_preference(canonical_model) == "priority_first":
            top_prios, _ = self._top_priority_maps()
            pinned_tagged = [
                (name, w, prio, fmt, 0) for (name, w, prio, fmt) in native if name in top_prios
            ] + [
                (name, w, prio, fmt, 1) for (name, w, prio, fmt) in fallback if name in top_prios
            ]
            if pinned_tagged:
                ordered_pinned = sorted(enumerate(pinned_tagged), key=lambda entry: (-entry[1][2], entry[1][4], entry[0]))
                providers_cfg = self.cfg.get("providers") or {}
                for _idx, (name, _w, _priority, upstream_format, _native_flag) in ordered_pinned:
                    keys = (providers_cfg.get(name) or {}).get("keys") or []
                    selected.extend([(name, upstream_format)] * max(1, len(keys)))
                native = [item for item in native if item[0] not in top_prios]
                fallback = [item for item in fallback if item[0] not in top_prios]
        if native:
            rotation_key = f"{canonical_model}|native|{client_format}|{','.join(format_order)}"
            selected.extend(
                self._order_provider_format(
                    native,
                    rotation_key,
                    f"{request_id}|{rotation_key}",
                    provider_select,
                    mutate_rotation=mutate_rotation,
                )
            )
        if fallback:
            rotation_key = f"{canonical_model}|fallback|{client_format}|{','.join(format_order)}"
            selected.extend(
                self._order_provider_format(
                    fallback,
                    rotation_key,
                    f"{request_id}|{rotation_key}",
                    provider_select,
                    mutate_rotation=mutate_rotation,
                )
            )
        return selected

    def _expand_weighted(self, items: List[Tuple[str, int]], canonical_model: str) -> List[str]:
        expanded: List[str] = []
        for name, w in items:
            expanded.extend([name] * max(1, w))
        if not expanded:
            return []
        with self._lock:
            idx = self._rr_model.get(canonical_model, 0) % len(expanded)
            self._rr_model[canonical_model] = (idx + 1) % len(expanded)
        return expanded[idx:] + expanded[:idx]

    def _provider_select_mode(self, canonical_model: str) -> str:
        routes = (self.cfg.get("models") or {}).get("routes") or {}
        route = routes.get(canonical_model) or {}
        mode = ""
        if isinstance(route, dict):
            mode = str(route.get("provider_select") or "").strip()
        if not mode:
            mode = str((self.cfg.get("routing") or {}).get("provider_select") or "priority_failover").strip()
        if mode not in PROVIDER_SELECT_MODES:
            return "priority_failover"
        return mode

    def _order_provider_format(
        self,
        items: List[Tuple[str, int, int, str]],
        rotation_key: str,
        random_key: str,
        provider_select: str,
        *,
        mutate_rotation: bool = True,
    ) -> List[Tuple[str, str]]:
        if provider_select == "priority_failover":
            ordered = sorted(enumerate(items), key=lambda entry: (-entry[1][2], entry[0]))
            expanded: List[Tuple[str, str]] = []
            providers_cfg = self.cfg.get("providers") or {}
            for _idx, (name, _w, _priority, upstream_format) in ordered:
                keys = (providers_cfg.get(name) or {}).get("keys") or []
                count = max(1, len(keys))
                expanded.extend([(name, upstream_format)] * count)
            return expanded

        pinned_prefix: List[Tuple[str, str]] = []
        if self._pinned_top_order:
            top_prios, _ = self._top_priority_maps()
            pinned_items = [item for item in items if item[0] in top_prios]
            if pinned_items:
                ordered_pinned = sorted(enumerate(pinned_items), key=lambda entry: (-entry[1][2], entry[0]))
                providers_cfg = self.cfg.get("providers") or {}
                for _idx, (name, _w, _priority, upstream_format) in ordered_pinned:
                    keys = (providers_cfg.get(name) or {}).get("keys") or []
                    pinned_prefix.extend([(name, upstream_format)] * max(1, len(keys)))
                items = [item for item in items if item[0] not in top_prios]

        expanded: List[Tuple[str, str]] = []
        for name, w, _priority, upstream_format in items:
            count = max(1, w) if provider_select == "weighted_rr" else 1
            expanded.extend([(name, upstream_format)] * count)
        if not expanded:
            return pinned_prefix
        if provider_select == "random":
            seed = int(hashlib.sha256(random_key.encode("utf-8")).hexdigest()[:16], 16)
            rng = random.Random(seed)
            rng.shuffle(expanded)
            return pinned_prefix + expanded
        with self._lock:
            idx = self._rr_model.get(rotation_key, 0) % len(expanded)
            if mutate_rotation:
                self._rr_model[rotation_key] = (idx + 1) % len(expanded)
        return pinned_prefix + expanded[idx:] + expanded[:idx]

    def preview_model_routing(
        self,
        canonical_model: str,
        *,
        client_format: str = "chat_completions",
        allowed_upstream_formats: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Dry-run the live provider selection for one model.

        Reuses the exact ordering logic of :meth:`iter_attempts` (model-route
        priority, runtime overrides, auto health penalties, format preference,
        rotation pointers and runtime cooldown filters) without consuming
        rotation state or mutating anything. Returns the ordered candidate
        list a request arriving right now would try.
        """
        if allowed_upstream_formats is None:
            allowed_upstream_formats = ["chat_completions", "responses", "anthropic_messages", GOOGLE_NATIVE_FORMAT]
        provider_formats = self._select_provider_attempts(
            canonical_model,
            request_id="routing-preview",
            client_format=client_format,
            allowed_upstream_formats=allowed_upstream_formats,
            mutate_rotation=False,
        )
        path: List[Dict[str, Any]] = []
        seen = set()
        for provider, upstream_format in provider_formats:
            for provider_model in self._provider_model_candidates(provider, canonical_model):
                candidate = (provider, upstream_format, provider_model)
                if candidate in seen:
                    continue
                seen.add(candidate)
                path.append(
                    {
                        "rank": len(path) + 1,
                        "provider": provider,
                        "upstream_format": upstream_format,
                        "provider_model": provider_model,
                    }
                )
        return path

    def _order_group_keys(self, provider, provider_model, candidates, unavailable):
        membership = self._groups[provider]
        groups = {}
        for index, _, fingerprint, supported in candidates:
            group = membership.get(fingerprint[:10])
            if group and supported and (provider, index) not in unavailable:
                groups[group["id"]] = group
        order = sorted(groups, key=lambda gid: -groups[gid].get("priority", 1))
        if len(order) > 1 and self.cfg["providers"][provider].get("group_mode") == "weighted":
            # Smooth weighted round robin, once per request regardless of retries or group size.
            with self._lock:
                slot = (provider, provider_model)
                if slot not in self._group_scores and len(self._group_scores) >= 4096:
                    self._group_scores.pop(next(iter(self._group_scores)))
                scores = self._group_scores.setdefault(slot, {})
                for stale_gid in [gid for gid in scores if gid not in groups]:
                    scores.pop(stale_gid, None)
                total = 0
                for gid, group in groups.items():
                    weight = group.get("weight", 1)
                    total += weight
                    scores[gid] = scores.get(gid, 0) + weight
                order.sort(key=scores.get, reverse=True)
                scores[order[0]] -= total
        rank = {gid: i for i, gid in enumerate(order)}
        return sorted(candidates, key=lambda c: rank.get(membership.get(c[2][:10], {}).get("id"), len(rank)))

    def _select_key_from_snapshot(
        self,
        provider: str,
        *,
        upstream_format: str = "chat_completions",
        provider_model: str = "",
        canonical_model: str = "",
        seen_candidates: Optional[set] = None,
        routing_trace: Any = None,
        unavail_providers: Dict[str, int],
        unavail_keys: Dict[Tuple[str, int], Tuple[str, int]],
        group_orders: dict,
    ) -> Optional[Tuple[int, str, str]]:
        prov_cd = unavail_providers.get(provider)
        if prov_cd is not None and routing_trace is None:
            return None

        candidates = self._prepared_key_candidates(
            provider, canonical_model, provider_model, _refresh=False
        )
        if not candidates:
            return None

        if prov_cd is not None:
            # Preserve exact trace order when routing_trace is requested.
            for index, raw_key, fingerprint, supported in candidates:
                candidate_id = (provider, index, provider_model, upstream_format)
                if seen_candidates is not None and candidate_id in seen_candidates:
                    continue
                if not supported:
                    if seen_candidates is not None:
                        seen_candidates.add(candidate_id)
                    _record_trace(
                        routing_trace,
                        "model_unsupported_by_key",
                        owner="proxy_routing",
                        provider=provider,
                        key_index=index,
                        key_id=fingerprint[:10],
                        key_masked=_mask_key(raw_key),
                        canonical_model=canonical_model,
                        provider_model=provider_model,
                        upstream_format=upstream_format,
                    )
            _record_trace(
                routing_trace,
                "provider_cooldown",
                provider=provider,
                cooldown_remaining_s=prov_cd,
            )
            return None

        if provider in self._groups and canonical_model not in self._group_aliases:
            slot = (provider, provider_model)
            if slot not in group_orders:
                group_orders[slot] = self._order_group_keys(provider, provider_model, candidates, unavail_keys)
            candidates = group_orders[slot]

        for index, raw_key, fingerprint, supported in candidates:
            candidate_id = (provider, index, provider_model, upstream_format)
            if seen_candidates is not None and candidate_id in seen_candidates:
                continue
            if not supported:
                if seen_candidates is not None:
                    seen_candidates.add(candidate_id)
                if routing_trace is not None:
                    _record_trace(
                        routing_trace,
                        "model_unsupported_by_key",
                        owner="proxy_routing",
                        provider=provider,
                        key_index=index,
                        key_id=fingerprint[:10],
                        key_masked=_mask_key(raw_key),
                        canonical_model=canonical_model,
                        provider_model=provider_model,
                        upstream_format=upstream_format,
                    )
                continue
            unavail = unavail_keys.get((provider, index))
            if unavail is None and raw_key:
                return (index, raw_key, fingerprint)
            if routing_trace is not None and unavail is not None:
                code, rem = unavail
                _record_trace(
                    routing_trace,
                    code,
                    cooldown_remaining_s=rem,
                    provider=provider,
                    key_index=index,
                    key_id=fingerprint[:10],
                    key_masked=_mask_key(raw_key),
                    canonical_model=canonical_model,
                    provider_model=provider_model,
                    upstream_format=upstream_format,
                )
        return None

    def _select_key(
        self,
        provider: str,
        *,
        upstream_format: str = "chat_completions",
        provider_model: str = "",
        canonical_model: str = "",
        seen_candidates: Optional[set] = None,
        routing_trace: Any = None,
    ) -> Optional[Tuple[int, str, str]]:
        now = time.time()
        providers_cfg = self.cfg.get("providers") or {}
        pcfg = providers_cfg.get(provider) or {}
        keys = pcfg.get("keys") or []
        if not keys:
            return None

        prepared = []
        for index, raw_key, fingerprint, supported in self._prepared_key_candidates(
            provider, canonical_model, provider_model
        ):
            candidate_id = (provider, index, provider_model, upstream_format)
            if seen_candidates is not None and candidate_id in seen_candidates:
                continue
            if not supported:
                if seen_candidates is not None:
                    seen_candidates.add(candidate_id)
                if routing_trace is not None:
                    _record_trace(
                        routing_trace,
                        "model_unsupported_by_key",
                        owner="proxy_routing",
                        provider=provider,
                        key_index=index,
                        key_id=fingerprint[:10],
                        key_masked=_mask_key(raw_key),
                        canonical_model=canonical_model,
                        provider_model=provider_model,
                        upstream_format=upstream_format,
                    )
                continue
            prepared.append((index, raw_key, fingerprint))

        unavailable_events = []
        selected: Optional[Tuple[int, str, str]] = None
        provider_cooldown_remaining = 0
        with self._lock:
            ps = self._providers_state.setdefault(provider, _ProviderState())
            if not ps.available(now):
                provider_cooldown_remaining = max(0, int(ps.cooldown_until - now))
            else:
                for index, raw_key, fingerprint in prepared:
                    ks = self._keys_state.setdefault((provider, index), _KeyState())
                    if ks.available(now) and raw_key:
                        selected = (index, raw_key, fingerprint)
                        break
                    if routing_trace is not None:
                        code = "key_disabled" if not ks.runtime_enabled or ks.disabled_until > now else "key_cooldown"
                        unavailable_events.append(
                            (
                                code,
                                index,
                                raw_key,
                                fingerprint,
                                max(0, int(max(ks.cooldown_until, ks.disabled_until) - now)),
                            )
                        )

        if provider_cooldown_remaining:
            if routing_trace is not None:
                _record_trace(
                    routing_trace,
                    "provider_cooldown",
                    provider=provider,
                    cooldown_remaining_s=provider_cooldown_remaining,
                )
            return None
        for code, index, raw_key, fingerprint, cooldown_remaining in unavailable_events:
            _record_trace(
                routing_trace,
                code,
                cooldown_remaining_s=cooldown_remaining,
                provider=provider,
                key_index=index,
                key_id=fingerprint[:10],
                key_masked=_mask_key(raw_key),
                canonical_model=canonical_model,
                provider_model=provider_model,
                upstream_format=upstream_format,
            )
        return selected

    def _provider_has_available_key(self, provider: str) -> bool:
        now = time.time()
        providers_cfg = self.cfg.get("providers") or {}
        pcfg = providers_cfg.get(provider) or {}
        keys = pcfg.get("keys") or []
        if not keys:
            return False

        with self._lock:
            ps = self._providers_state.setdefault(provider, _ProviderState())
            if not ps.available(now):
                return False
            for i, key in enumerate(keys):
                ks = self._keys_state.setdefault((provider, i), _KeyState())
                if ks.available(now) and key_value(key):
                    return True
        return False

    def _compute_provider_formats(self, provider: str) -> Dict[str, Dict[str, Any]]:
        pcfg = (self.cfg.get("providers") or {}).get(provider) or {}
        raw_formats = pcfg.get("formats")
        if isinstance(raw_formats, dict):
            return raw_formats
        chat_path = pcfg.get("chat_completions_path") or "/v1/chat/completions"
        if not str(chat_path).startswith("/"):
            chat_path = "/" + str(chat_path)
        return {
            "chat_completions": {"enabled": True, "path": str(chat_path)},
            "responses": {"enabled": False, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }

    def _provider_formats(self, provider: str) -> Dict[str, Dict[str, Any]]:
        cached = self._provider_formats_cache.get(provider)
        if cached is not None:
            return cached
        res = self._compute_provider_formats(provider)
        self._provider_formats_cache[provider] = res
        return res

    def _supported_formats(self, provider: str, format_order: List[str]) -> List[str]:
        formats = self._provider_formats(provider)
        supported = []
        for fmt in format_order:
            entry = formats.get(fmt) or {}
            if isinstance(entry, dict) and entry.get("enabled", False):
                supported.append(fmt)
        return supported

    def _first_supported_format(self, provider: str, format_order: List[str]) -> Optional[str]:
        supported = self._supported_formats(provider, format_order)
        return supported[0] if supported else None

    def _format_path(self, provider: str, upstream_format: str) -> str:
        formats = self._provider_formats(provider)
        entry = formats.get(upstream_format) or {}
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path and upstream_format == "chat_completions":
            path = ((self.cfg.get("providers") or {}).get(provider) or {}).get("chat_completions_path")
        if not path:
            defaults = {
                "chat_completions": "/v1/chat/completions",
                "responses": "/v1/responses",
                "anthropic_messages": "/v1/messages",
                GOOGLE_NATIVE_FORMAT: "/v1beta/models/{model}:generateContent",
                "embeddings": "/v1/embeddings",
                "rerank": "/v1/rerank",
            }
            path = defaults.get(upstream_format, "/v1/chat/completions")
        if not str(path).startswith("/"):
            path = "/" + str(path)
        return str(path)

    def _attempt_static_details(
        self,
        provider: str,
        upstream_format: str,
    ) -> Tuple[str, Dict[str, str], set, Tuple[str, ...], str, str]:
        cache_key = (provider, upstream_format)
        cached = self._attempt_static_cache.get(cache_key)
        if cached is not None:
            return cached

        pcfg = (self.cfg.get("providers") or {}).get(provider) or {}
        base_url = pcfg.get("base_url") or ""
        url = join_base_url(base_url, self._format_path(provider, upstream_format))

        headers = dict(pcfg.get("headers") or {})
        configured_ua = ""
        for header_name in list(headers.keys()):
            if str(header_name).lower() == "user-agent":
                configured_ua = configured_ua or str(headers.get(header_name) or "").strip()
                headers.pop(header_name, None)
        header_names_lower = {str(k).lower() for k in headers}
        headers["Content-Type"] = "application/json"
        if upstream_format == GOOGLE_NATIVE_FORMAT and "authorization" not in header_names_lower:
            headers.pop("Authorization", None)
        fwd_list = tuple(str(h) for h in (pcfg.get("forward_client_headers") or []) if str(h))
        provider_ua = str(pcfg.get("user_agent") or "").strip()
        default_ua = provider_ua or configured_ua or "Mozilla/5.0"
        headers["User-Agent"] = default_ua
        cached = (url, headers, header_names_lower, fwd_list, configured_ua, provider_ua)
        if len(self._attempt_static_cache) > 512:
            with self._lock:
                self._attempt_static_cache.clear()
        self._attempt_static_cache[cache_key] = cached
        return cached

    def _build_attempt_details(
        self,
        provider: str,
        canonical_model: str,
        key: str,
        *,
        key_index: Optional[int] = None,
        upstream_format: str = "chat_completions",
        client_headers: Optional[Dict[str, str]] = None,
        provider_model: Optional[str] = None,
        is_stream: bool = False,
    ) -> Tuple[str, Dict[str, str], str, Optional[str]]:
        """返回 (url, headers, provider_model, proxy_url)。
        proxy 优先级：key.proxy > provider.proxy > 全局 proxy > None（直连）。
        内网/单标签主机（docker 服务名等）自动绕过代理直连（NO_PROXY 惯例）。
        client_headers: 客户端原始请求头，按 provider 的 forward_client_headers 白名单透传。"""
        url, base_headers, header_names_lower, fwd_list, _configured_ua, provider_ua = (
            self._attempt_static_details(provider, upstream_format)
        )

        headers = dict(base_headers)
        if client_headers:
            if fwd_list:
                for hdr_name in fwd_list:
                    if str(hdr_name).lower() not in header_names_lower:
                        value = client_headers.get(hdr_name) or client_headers.get(hdr_name.title())
                        if value:
                            headers[hdr_name] = value
            if not provider_ua:
                client_ua = client_headers.get("User-Agent") or client_headers.get("user-agent")
                if client_ua:
                    headers["User-Agent"] = client_ua

        if upstream_format == GOOGLE_NATIVE_FORMAT:
            if "x-goog-api-key" not in header_names_lower:
                headers["x-goog-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"

        key_idx_i = -1 if key_index is None else int(key_index)
        proxy_key = (provider, key_idx_i, upstream_format)
        proxy_url = self._proxy_cache.get(proxy_key, _UNSET_PROXY)
        if proxy_url is _UNSET_PROXY:
            pcfg = (self.cfg.get("providers") or {}).get(provider) or {}
            key_entry = None
            keys = pcfg.get("keys") or []
            if 0 <= key_idx_i < len(keys):
                key_entry = keys[key_idx_i]
            # 内网/单标签主机（docker 服务名等）绕过代理直连——公网出口代理无法
            # 回源 docker 内嵌 DNS，会 502；详见 proxy_utils.should_bypass_proxy。
            proxy_url = resolve_upstream_proxy(url, key_proxy(key_entry), pcfg.get("proxy"), self.cfg.get("proxy"))
            if len(self._proxy_cache) >= 2048:
                self._proxy_cache.clear()
            self._proxy_cache[proxy_key] = proxy_url

        resolved_provider_model = provider_model or model_registry.resolve_provider_model(
            self.cfg, provider, canonical_model
        )
        if upstream_format == GOOGLE_NATIVE_FORMAT:
            url = _google_attempt_url(url, resolved_provider_model, is_stream)
        return url, headers, resolved_provider_model, proxy_url
