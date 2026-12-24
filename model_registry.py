#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import concurrent.futures
import copy
import datetime
from functools import lru_cache
import hashlib
import json
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.error import URLError
from urllib.parse import urlparse

from proxy_utils import key_fingerprint, key_proxy, key_value, resolve_upstream_proxy


_cached_models_by_provider: Dict[str, Dict[str, Any]] = {}
_union_model_id_set: set = set()

# --- Config version + caches (perf: avoid SHA256 / deep-copy on every poll) ---
#
# _config_version is a monotonic counter bumped on every config change or
# capability update.  It replaces the expensive _union_signature() deep-copy
# and provider_config_signature() SHA256 as the primary cache-validity check.
#
# _union_dirty is set True whenever provider_model_capabilities changes.
# The next models_from_capabilities() call rebuilds the snapshot lazily,
# avoiding redundant full rebuilds when multiple providers are discovered
# sequentially by the background discovery queue.
#
# _signature_cache stores (config_version, signature) per provider so that
# repeated provider_config_signature() calls within the same config generation
# are O(1) instead of O(json.dumps + sha256).
_config_version: int = 0
_union_dirty: bool = False
_signature_cache: Dict[str, Tuple[int, str]] = {}
_cache_lock = threading.Lock()
_union_rebuild_lock = threading.Lock()

# Monotonic counter bumped whenever provider_model_capabilities change
# (discovery success/failure, pending mark, config edit).  The frontend
# polls this via /-/admin/metrics to detect that model capabilities have
# been updated without needing to fetch the full capabilities payload on
# every 5-second refresh.
_models_version: int = 0

_EMPTY_ALIAS_TABLE: Dict[str, Any] = {
    "entries": (),
    "by_alias": {},
    "live_by_alias": {},
    "live_group_raws": frozenset(),
    "live_provider_raws": frozenset(),
    "conflicts": (),
}
_ALIAS_ID_RE = re.compile(r"[\w./-]{1,128}")
_alias_table_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}


def models_version() -> int:
    """Return the current model-capabilities version counter.

    This is a monotonic counter bumped whenever provider_model_capabilities
    change (discovery success/failure, pending mark, config edit, restore).
    The frontend polls this via /-/admin/metrics to detect that model
    capabilities have been updated without needing to fetch the full
    capabilities payload on every 5-second refresh.
    """
    return _models_version


def bump_models_version() -> None:
    """Increment the model-capabilities version counter and mark union dirty.

    Called from sse2json.py / admin_routes.py paths that modify
    provider_model_capabilities or runtime provider/key enabled states.
    """
    global _models_version, _union_dirty
    with _cache_lock:
        _models_version += 1
        _union_dirty = True
        _cached_models_by_provider.clear()
        _alias_table_cache.clear()


def _provider_runtime_enabled(router, provider: str) -> bool:
    if router is None:
        return True
    fn = getattr(router, "is_provider_runtime_enabled", None)
    if callable(fn):
        try:
            return bool(fn(provider))
        except Exception:
            return True
    return True


def _provider_enabled_key_indices(config: Dict[str, Any], router, provider: str) -> Optional[List[int]]:
    """Return enabled key indices ONLY when at least one key is runtime-disabled.

    Returns None on the fast path (no router, no keys, or all keys enabled)
    so the common case incurs zero per-model filtering overhead.
    """
    if router is None:
        return None
    keys = ((config.get("providers") or {}).get(str(provider)) or {}).get("keys") or []
    if not keys:
        return None
    fn = getattr(router, "runtime_enabled_key_indices", None)
    if not callable(fn):
        return None
    try:
        indices = fn(provider)
    except Exception:
        return None
    if indices is None or len(indices) >= len(keys):
        return None
    return list(indices)


def _any_enabled_key_supports_model(
    config: Dict[str, Any],
    provider: str,
    enabled_indices: Optional[List[int]],
    canonical_model: str = "",
    raw_model: str = "",
) -> bool:
    if enabled_indices is None:
        return True
    if not enabled_indices:
        return False
    return any(
        key_supports_provider_model(config, provider, idx, canonical_model, raw_model) is not False
        for idx in enabled_indices
    )


def _router_runtime_disabled_sig(config: Dict[str, Any], router) -> Tuple[Any, ...]:
    if router is None:
        return ()
    disabled_parts: List[Any] = []
    for pname in (config.get("providers") or {}):
        provider = str(pname)
        if not _provider_runtime_enabled(router, provider):
            disabled_parts.append((provider, False))
            continue
        indices = _provider_enabled_key_indices(config, router, provider)
        if indices is not None:
            disabled_parts.append((provider, tuple(indices)))
    return tuple(disabled_parts)


def union_model_ids() -> set:
    return set(_union_model_id_set)


def restore_union_model_ids(model_ids) -> None:
    global _union_model_id_set
    _union_model_id_set = set(str(mid) for mid in (model_ids or []) if str(mid or "").strip())


def provider_model_disabled(config: Dict[str, Any], provider: str, canonical_model: str) -> bool:
    if not provider or not canonical_model:
        return False
    disabled = ((config.get("models") or {}).get("provider_model_disabled") or {}).get(provider) or {}
    if not isinstance(disabled, dict):
        return False
    model = str(canonical_model or "").strip()
    if not model:
        return False
    return bool(disabled.get(model) or disabled.get(model.lower()))


def provider_model_id_disabled(
    config: Dict[str, Any],
    provider: str,
    model_id: str,
    canonical_map: Optional[Dict[str, str]] = None,
) -> bool:
    if provider_model_disabled(config, provider, model_id):
        return True
    raw_model = str(model_id or "").strip()
    if not raw_model or not isinstance(canonical_map, dict):
        return False
    mapped_raw = canonical_map.get(raw_model)
    if mapped_raw is None:
        mapped_raw = canonical_map.get(raw_model.lower())
    if mapped_raw is not None and provider_model_disabled(
        config, provider, str(mapped_raw)
    ):
        return True
    for canonical, raw in canonical_map.items():
        if str(raw or "").strip() == raw_model and provider_model_disabled(config, provider, str(canonical)):
            return True
    return False


def provider_model_request_disabled(
    config: Dict[str, Any],
    provider: str,
    canonical_model: str,
    canonical_map: Optional[Dict[str, str]] = None,
) -> bool:
    """Check a client-facing model without confusing it with a raw model id."""
    manual_map = ((config.get("models") or {}).get("provider_model_map") or {}).get(provider) or {}
    if isinstance(manual_map, dict):
        raw_model = manual_map.get(canonical_model)
        if raw_model is None:
            raw_model = manual_map.get(str(canonical_model or "").lower())
        raw_model = str(raw_model or "").strip()
        if raw_model:
            return provider_model_disabled(config, provider, raw_model)
    return provider_model_id_disabled(
        config, provider, canonical_model, canonical_map
    )


def _manual_raw_claims(config: Dict[str, Any], provider: str) -> Dict[str, str]:
    manual_map = ((config.get("models") or {}).get("provider_model_map") or {}).get(provider) or {}
    if not isinstance(manual_map, dict):
        return {}
    claims = {}
    for canonical, raw in manual_map.items():
        raw_id = str(raw or "").strip()
        canonical_id = str(canonical or "").strip()
        if raw_id and canonical_id:
            claims[raw_id] = canonical_id
    return claims


def provider_model_auto_hidden_by_manual_map(
    config: Dict[str, Any],
    provider: str,
    canonical_model: str,
    canonical_map: Optional[Dict[str, str]] = None,
    *,
    manual_claims: Optional[Dict[str, str]] = None,
) -> bool:
    if not canonical_model:
        return False
    manual_map = ((config.get("models") or {}).get("provider_model_map") or {}).get(provider) or {}
    if isinstance(manual_map, dict) and manual_map:
        manual_raw = manual_map.get(canonical_model)
        if manual_raw is None:
            manual_raw = manual_map.get(str(canonical_model).lower())
        if str(manual_raw or "").strip():
            return True
    elif manual_claims is None:
        return False
    if not isinstance(canonical_map, dict):
        return False
    raw_model = canonical_map.get(canonical_model)
    if raw_model is None:
        raw_model = canonical_map.get(str(canonical_model).lower())
    raw_model = str(raw_model or "").strip()
    if not raw_model:
        return False
    claims = _manual_raw_claims(config, provider) if manual_claims is None else manual_claims
    manual_canonical = claims.get(raw_model)
    return bool(manual_canonical and manual_canonical != str(canonical_model or "").strip())


def canonical_model_visible(
    config: Dict[str, Any],
    provider: str,
    canonical_model: str,
    canonical_map: Optional[Dict[str, str]] = None,
    variant_map: Optional[Dict[str, List[str]]] = None,
) -> bool:
    """Whether a discovered canonical id should appear in the client catalog.

    Aggregator providers keep several live vendor copies per canonical; the
    canonical only disappears when the canonical id itself is disabled or
    EVERY copy is disabled — a disabled primary copy alone (the historical
    behavior) used to hide models that still had healthy siblings.
    """
    if provider_model_disabled(config, provider, canonical_model):
        return False
    raw_model = ""
    if isinstance(canonical_map, dict):
        raw_model = str(
            canonical_map.get(str(canonical_model or ""))
            or canonical_map.get(str(canonical_model or "").lower())
            or ""
        ).strip()
    if not raw_model or not provider_model_disabled(config, provider, raw_model):
        return True
    for raw in (variant_map or {}).get(str(canonical_model or "")) or (variant_map or {}).get(
        str(canonical_model or "").lower()
    ) or []:
        raw = str(raw or "").strip()
        if raw and not provider_model_disabled(config, provider, raw):
            return True
    return False


def has_cached_models(cache_key: str) -> bool:
    return cache_key in _cached_models_by_provider


def bump_config_version() -> None:
    """Increment the config version, invalidating all derived caches.

    Called internally by clear_cache() and _store_provider_capabilities().
    External callers (sse2json._apply_runtime_config) should call this after
    a hot-swap so that signature caches and snapshot validity checks pick up
    the new config generation.
    """
    global _config_version, _union_dirty
    with _cache_lock:
        _config_version += 1
        _union_dirty = True
        _signature_cache.clear()
        _alias_table_cache.clear()


def get_config_version() -> int:
    return _config_version


def clear_cache(provider: Optional[str] = None) -> None:
    global _union_model_id_set
    bump_config_version()
    with _cache_lock:
        if provider:
            _cached_models_by_provider.pop(str(provider), None)
            _cached_models_by_provider.pop("__union__", None)
            return
        _cached_models_by_provider.clear()
        _union_model_id_set.clear()


def _safe_model_id(value: str) -> str:
    normalized = str(value or "").strip().lower().replace("\\", "/")
    normalized = re.sub(r"[\s_]+", "-", normalized)
    normalized = re.sub(r"-{2,}", "-", normalized)
    parts = [part.strip("-") for part in normalized.split("/") if part.strip("-")]
    return "/".join(parts)


def normalize_model_id(provider_name: str, mid: str) -> Tuple[str, list]:
    _ = provider_name
    s = (mid or "").strip()
    if not s:
        return s, []
    s_lower = s.lower()
    safe = _safe_model_id(s)
    best = safe
    candidates = [safe]
    if s_lower != safe:
        candidates.append(s_lower)
    if "/" in safe:
        parts = [p for p in safe.split("/") if p]
        if len(parts) >= 2:
            last = parts[-1]
            if last:
                best = last
                candidates.append(last)
    return best, _dedupe(candidates)


def _dedupe(values: List[str]) -> List[str]:
    seen = set()
    out = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _extract_model_items(data) -> List[Dict[str, Any]]:
    raw_list = data.get("data", data) if isinstance(data, dict) else data
    if isinstance(raw_list, dict) and "data" in raw_list:
        raw_list = raw_list["data"]
    if not isinstance(raw_list, list):
        return []
    return [m for m in raw_list if isinstance(m, dict)]


def _created_at_from_model(m: Dict[str, Any]) -> str:
    created_ts = m.get("created", 0)
    if created_ts and isinstance(created_ts, (int, float)):
        try:
            ts = float(created_ts)
            # Some providers emit millisecond epochs; anything beyond the
            # datetime-supported year range (9999-12-31) is downscaled before
            # conversion so one malformed entry cannot abort the whole
            # provider's model discovery.
            if ts > 253402300799:
                ts /= 1000.0
            if ts > 253402300799:
                return ""
            return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return ""
    return ""


def _provider_enabled_formats(pcfg: Dict[str, Any]) -> List[str]:
    raw_formats = pcfg.get("formats") or {}
    if not isinstance(raw_formats, dict):
        return ["chat_completions"]
    formats = []
    for fmt, entry in raw_formats.items():
        if isinstance(entry, dict) and entry.get("enabled", False):
            formats.append(str(fmt))
    return formats or ["chat_completions"]


def _sanitize_error(err: Exception, keys: List[Any]) -> str:
    msg = str(err or "")
    for key in keys or []:
        key_s = key_value(key)
        if key_s:
            msg = msg.replace(key_s, "***")
    return msg


def provider_config_signature(config: Dict[str, Any], provider: str) -> str:
    # Fast path: if the config version hasn't changed since we last computed
    # the signature for this provider, return the cached value.  This avoids
    # a json.dumps + sha256 on every dashboard poll (every ~5 s × N providers).
    cached = _signature_cache.get(provider)
    if cached and cached[0] == _config_version:
        return cached[1]
    pcfg = ((config.get("providers") or {}).get(provider) or {})
    payload = {
        "base_url": pcfg.get("base_url") or "",
        "models_path": pcfg.get("models_path") or ("/v1beta/models" if is_google_native_provider(pcfg) else "/v1/models"),
        "keys": [
            {
                "value": key_value(entry),
                "proxy": key_proxy(entry),
            }
            for entry in (pcfg.get("keys") or [])
        ],
        "proxy": pcfg.get("proxy") or {},
        "headers": pcfg.get("headers") or {},
        "user_agent": pcfg.get("user_agent") or "",
        "formats": pcfg.get("formats") or {},
    }
    raw = json.dumps(payload, sort_keys=True, default=str)
    sig = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with _cache_lock:
        _signature_cache[provider] = (_config_version, sig)
    return sig


def parse_provider_models(
    provider: str,
    upstream_data,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], List[str], Dict[str, List[str]]]:
    """Parse an upstream /v1/models payload.

    Returns (union_map, canonical_map, raw_ids, variant_map). Aggregator
    providers expose the same base model once per vendor copy
    (``sail/deepseek-v4-flash-0731``, ``runware/deepseek-v4-flash-0731``, …);
    all copies collapse into one canonical id and ``variant_map`` records the
    1-to-many canonical → [raw copies] mapping (primary/shortest first) so
    routing can fail over between sibling copies.
    """
    union_map: Dict[str, Dict[str, Any]] = {}
    canonical_map: Dict[str, str] = {}
    raw_ids: List[str] = []
    variant_map: Dict[str, List[str]] = {}

    for m in _extract_model_items(upstream_data):
        mid = m.get("id") or m.get("model") or m.get("name") or ""
        if not mid:
            continue
        raw_mid = str(mid)
        raw_ids.append(raw_mid)
        best_canonical, candidates = normalize_model_id(provider, raw_mid)
        if not best_canonical:
            continue
        matched = best_canonical
        for c in candidates:
            if c in union_map:
                matched = c
                break
        if matched not in union_map:
            display = m.get("display_name") or m.get("name") or best_canonical
            union_map[matched] = {
                "type": "model",
                "id": matched,
                "display_name": display,
                "created_at": _created_at_from_model(m),
            }
        prev = canonical_map.get(matched)
        if not prev or (len(raw_mid) < len(str(prev))):
            canonical_map[matched] = raw_mid
        bucket = variant_map.setdefault(matched, [])
        if raw_mid not in bucket:
            bucket.append(raw_mid)

    # Deterministic order: the canonical_map primary (shortest raw) first,
    # then remaining copies by (length, id).
    for canonical, raws in variant_map.items():
        primary = canonical_map.get(canonical) or ""
        ordered = [raw for raw in sorted(raws, key=lambda item: (len(item), item)) if raw != primary]
        variant_map[canonical] = ([primary] if primary else []) + ordered

    return union_map, canonical_map, raw_ids, variant_map


# P3 raw-drift migration hook. Registered by sse2json on startup; called with
# (provider, migrations) after a successful discovery refresh. Migrations is a
# list of (canonical, old_raw, new_raw) tuples. The hook is responsible for
# persisting through the config manager, auditing, and rebuilding the runtime.
model_mapping_migration_hook = None


def _strip_vendor(mid: str) -> str:
    best, _candidates = normalize_model_id("", str(mid or ""))
    return str(best or "")


def detect_mapping_drift(provider: str, manual_map, raw_ids) -> list:
    """Detect manual-map raws that vanished from the fresh discovery list and
    have a unique same-basename successor (e.g. ``...-0731`` -> ``...-0921``).

    Returns a list of ``(canonical, old_raw, new_raw)`` migrations. Only a
    UNIQUE best candidate triggers migration; ambiguous matches (several
    vendor copies) are left untouched for the operator to resolve.
    """
    raw_set = {str(r or "").strip() for r in (raw_ids or []) if str(r or "").strip()}
    if not isinstance(manual_map, dict) or not raw_set:
        return []
    migrations = []
    for canonical, raw_old in manual_map.items():
        if not isinstance(raw_old, str) or not raw_old.strip():
            continue
        raw_old = raw_old.strip()
        if raw_old in raw_set:
            continue
        old_base = _strip_vendor(raw_old)
        old_base_no_digits = re.sub(r"[\d.:;_-]+$", "", old_base)
        best = None
        best_score = 0
        ambiguous = False
        for cand in raw_set:
            cand_base = _strip_vendor(cand)
            score = 0
            if cand_base == old_base:
                score = 3
            elif (
                old_base_no_digits
                and len(old_base_no_digits) >= 6
                and cand_base != old_base
                and re.sub(r"[\d.:;_-]+$", "", cand_base) == old_base_no_digits
            ):
                score = 1
            if score <= 0:
                continue
            if score > best_score:
                best = cand
                best_score = score
                ambiguous = False
            elif score == best_score:
                ambiguous = True
        if best and not ambiguous:
            migrations.append((str(canonical), raw_old, best))
    return migrations


def _store_provider_capabilities(
    config: Dict[str, Any],
    provider: str,
    *,
    status: str,
    canonical_map: Optional[Dict[str, str]] = None,
    raw_ids: Optional[List[str]] = None,
    variant_map: Optional[Dict[str, List[str]]] = None,
    error: str = "",
) -> None:
    models_cfg = config.setdefault("models", {})
    caps = models_cfg.setdefault("provider_model_capabilities", {})
    pcfg = (config.get("providers") or {}).get(provider) or {}

    # Get existing entry to preserve data on error/pending
    existing = caps.get(provider) if isinstance(caps.get(provider), dict) else {}

    if status == "error":
        models_list = list(raw_ids) if raw_ids else list(existing.get("models") or [])
        cmap = dict(canonical_map) if canonical_map else dict(existing.get("canonical_map") or {})
        vmap = dict(variant_map) if variant_map else dict(existing.get("variant_map") or {})
    else:
        models_list = list(raw_ids or [])
        cmap = dict(canonical_map or {})
        vmap = dict(variant_map or {})

    entry = {
        "status": status,
        "fetched_at": int(time.time()),
        "models": models_list,
        "canonical_map": cmap,
        "variant_map": vmap,
        "formats": _provider_enabled_formats(pcfg),
        "config_signature": provider_config_signature(config, provider),
    }
    if error:
        entry["error"] = error
    # P3: after a successful refresh, detect manual-map raws that no longer
    # exist upstream and have a unique successor (e.g. version bump
    # 0731 -> 0921). The sse2json hook persists + audits the migration.
    if status in ("ok", "stale") and callable(model_mapping_migration_hook):
        manual_map = ((config.get("models") or {}).get("provider_model_map") or {}).get(provider)
        if isinstance(manual_map, dict) and manual_map:
            try:
                migrations = detect_mapping_drift(provider, manual_map, models_list)
                if migrations:
                    model_mapping_migration_hook(provider, migrations)
            except Exception:
                logging.getLogger(__name__).exception(
                    "mapping drift hook failed for provider %s", provider,
                )
    # Write the capability entry and bump version atomically under the cache
    # lock.  Concurrent readers (rebuild_models_union_snapshot,
    # _rebuild_union_model_ids_from_capabilities) iterate caps without their
    # own lock, so an unsynchronized caps[provider] = entry here can trigger
    # "dictionary changed size during iteration" in those readers.
    global _union_dirty, _models_version
    with _cache_lock:
        caps[provider] = entry
        _union_dirty = True
        _models_version += 1


def store_capability(config: Dict[str, Any], provider: str, entry: Dict[str, Any]) -> None:
    """Thread-safe write of a capability entry into config.

    Used by sse2json._merge_provider_model_capability_from to avoid the
    "dictionary changed size during iteration" race that occurs when an
    unsynchronized caps[provider] = ... runs concurrently with readers
    iterating caps.items().
    """
    models_cfg = config.setdefault("models", {})
    caps = models_cfg.setdefault("provider_model_capabilities", {})
    global _union_dirty, _models_version
    with _cache_lock:
        caps[provider] = copy.deepcopy(entry)
        _union_dirty = True
        _models_version += 1


def _rebuild_union_model_ids_from_capabilities(config: Dict[str, Any]) -> None:
    global _union_model_id_set
    models_cfg = config.get("models") or {}
    caps = models_cfg.get("provider_model_capabilities") or {}
    disabled_all = models_cfg.get("provider_model_disabled") or {}
    manual_all = models_cfg.get("provider_model_map") or {}
    model_ids = set()
    if isinstance(caps, dict):
        # Snapshot keys to avoid "dictionary changed size during iteration"
        # when a discovery thread writes caps[provider] concurrently.
        for provider, entry in list(caps.items()):
            if not isinstance(entry, dict) or entry.get("status") not in ("ok", "error", "pending"):
                continue
            provider_name = str(provider)
            canonical_map = entry.get("canonical_map") or {}
            if not isinstance(canonical_map, dict) or not canonical_map:
                continue
            has_disabled = bool(disabled_all.get(provider_name)) if isinstance(disabled_all, dict) else False
            has_manual = bool(manual_all.get(provider_name)) if isinstance(manual_all, dict) else False
            if not has_disabled and not has_manual:
                model_ids.update(str(mid).strip() for mid in canonical_map.keys() if str(mid or "").strip())
                continue
            variant_map = entry.get("variant_map") or {}
            manual_claims = _manual_raw_claims(config, provider_name) if has_manual else {}
            for mid in canonical_map.keys():
                model_id = str(mid or "").strip()
                if (
                    model_id
                    and (not has_disabled or canonical_model_visible(config, provider_name, model_id, canonical_map, variant_map))
                    and (
                        not has_manual
                        or not provider_model_auto_hidden_by_manual_map(
                            config, provider_name, model_id, canonical_map, manual_claims=manual_claims
                        )
                    )
                ):
                    model_ids.add(model_id)
    _union_model_id_set = model_ids


def rebuild_union_model_ids_from_capabilities(config: Dict[str, Any]) -> None:
    _rebuild_union_model_ids_from_capabilities(config)


def _models_payload_from_ids(model_ids: List[str]) -> Dict[str, Any]:
    seen = set()
    models = []
    for model_id in model_ids or []:
        mid = str(model_id or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        models.append({"type": "model", "id": mid, "display_name": mid, "created_at": ""})
    return {
        "data": models,
        "has_more": False,
        "first_id": models[0]["id"] if models else "",
        "last_id": models[-1]["id"] if models else "",
    }


def _store_models_union_snapshot(
    config: Dict[str, Any],
    *,
    models_source: str,
    payload: Dict[str, Any],
    signature: Dict[str, Any],
    provider: str = "",
) -> None:
    models_cfg = config.setdefault("models", {})
    model_ids = [str(m.get("id") or "") for m in payload.get("data") or [] if isinstance(m, dict) and str(m.get("id") or "").strip()]
    models_cfg["models_union_snapshot"] = {
        "status": "ok",
        "built_at": int(time.time()),
        "models_source": models_source,
        "provider": provider,
        "signature": signature,
        "config_version": _config_version,
        "model_ids": model_ids,
        "payload": payload,
    }


def _union_signature(
    config: Dict[str, Any],
    *,
    models_source: str,
    provider: str = "",
    configured_model_ids: Optional[List[str]] = None,
    alias_table: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    providers_cfg = config.get("providers") or {}
    caps = ((config.get("models") or {}).get("provider_model_capabilities") or {})
    provider_names = [provider] if provider else list(providers_cfg.keys())
    providers = {}
    if isinstance(caps, dict):
        for pname in provider_names:
            pcfg = providers_cfg.get(str(pname)) or {}
            if not pcfg.get("enabled", True):
                continue
            entry = caps.get(str(pname)) or {}
            if not isinstance(entry, dict):
                continue
            canonical_map = entry.get("canonical_map") or {}
            raw_models = entry.get("models") or []
            providers[str(pname)] = {
                "status": str(entry.get("status") or ""),
                "fetched_at": int(entry.get("fetched_at") or 0),
                "canonical_count": len(canonical_map) if isinstance(canonical_map, dict) else 0,
                "models_count": len(raw_models) if isinstance(raw_models, list) else 0,
            }
    group_meta = {}
    for pname in provider_names:
        pcfg = providers_cfg.get(str(pname)) or {}
        if not isinstance(pcfg, dict):
            continue
        groups = pcfg.get("key_groups") or []
        aliases = pcfg.get("group_aliases") or []
        hide_all = bool(pcfg.get("hide_all_defaults"))
        if groups or aliases or hide_all:
            group_meta[str(pname)] = {
                "hide_all_defaults": hide_all,
                "group_aliases": len(aliases),
                "groups": [
                    (
                        str(g.get("id") or ""),
                        str(g.get("alias_prefix") or ""),
                        str(g.get("alias_suffix") or ""),
                        bool(g.get("hide_default")),
                        tuple(str(m or "") for m in (g.get("disabled_models") or ())),
                        tuple(str(m.get("id") if isinstance(m, dict) else m or "") for m in (g.get("static_models") or ())),
                    )
                    for g in groups if isinstance(g, dict)
                ],
            }
    return {
        "models_source": models_source,
        "provider": provider,
        "providers": providers,
        "configured_model_ids": (
            list(configured_model_ids)
            if configured_model_ids is not None
            else _configured_model_ids(config, provider or None, alias_table=alias_table)
        ),
        "hidden_defaults": {p: c["hidden_defaults"] for p, c in (config.get("providers") or {}).items()
                            if c.get("hidden_defaults")},
        "group_meta": group_meta,
        "provider_model_map": copy_provider_model_maps(config, provider or None),
        "provider_model_disabled": copy_disabled_provider_models(config, provider or None),
    }


def copy_provider_model_maps(config: Dict[str, Any], provider: Optional[str] = None) -> Dict[str, Any]:
    maps = (config.get("models") or {}).get("provider_model_map") or {}
    if not isinstance(maps, dict):
        return {}
    if provider:
        entry = maps.get(provider) or {}
        return {provider: dict(entry)} if isinstance(entry, dict) and entry else {}
    return {
        str(p): dict(entry)
        for p, entry in maps.items()
        if isinstance(entry, dict) and entry
    }


def copy_disabled_provider_models(config: Dict[str, Any], provider: Optional[str] = None) -> Dict[str, Any]:
    disabled = (config.get("models") or {}).get("provider_model_disabled") or {}
    if not isinstance(disabled, dict):
        return {}
    if provider:
        entry = disabled.get(provider) or {}
        return {provider: dict(entry)} if isinstance(entry, dict) and entry else {}
    return {
        str(p): dict(entry)
        for p, entry in disabled.items()
        if isinstance(entry, dict) and entry
    }


def _snapshot_payload_if_current(
    config: Dict[str, Any],
    *,
    models_source: str,
    signature: Dict[str, Any],
    provider: str = "",
) -> Optional[Dict[str, Any]]:
    snapshot = ((config.get("models") or {}).get("models_union_snapshot") or {})
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("status") != "ok":
        return None
    if str(snapshot.get("models_source") or "") != models_source:
        return None
    if str(snapshot.get("provider") or "") != provider:
        return None
    # Fast path: compare config_version (O(1)) before falling back to the
    # expensive deep-dict comparison of the full signature.
    snap_version = snapshot.get("config_version")
    if snap_version is not None:
        if snap_version != _config_version:
            return None
    elif snapshot.get("signature") != signature:
        # Backward-compat: old snapshots without config_version fall back
        # to the full signature comparison.
        return None
    payload = snapshot.get("payload") or {}
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return None
    return payload


def _configured_model_ids(
    config: Dict[str, Any],
    provider: Optional[str] = None,
    *,
    alias_table: Optional[Dict[str, Any]] = None,
    router=None,
) -> List[str]:
    models_cfg = config.get("models") or {}
    providers_cfg = config.get("providers") or {}
    provider_names = [provider] if provider else list(providers_cfg.keys())
    out: List[str] = []

    for pname in provider_names:
        provider_name = str(pname or "")
        pcfg = providers_cfg.get(provider_name) or {}
        if not pcfg.get("enabled", True) or not _provider_runtime_enabled(router, provider_name):
            continue
        enabled_indices = _provider_enabled_key_indices(config, router, provider_name)
        if enabled_indices is not None and not enabled_indices:
            continue
        start = len(out)
        for mid in provider_static_models(config, provider_name):
            if (
                mid
                and not provider_model_disabled(config, provider_name, mid)
                and _any_enabled_key_supports_model(config, provider_name, enabled_indices, mid, mid)
            ):
                out.append(mid)

        manual_map = (models_cfg.get("provider_model_map") or {}).get(provider_name) or {}
        if isinstance(manual_map, dict):
            caps = (models_cfg.get("provider_model_capabilities") or {}).get(provider_name) or {}
            canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
            out.extend(
                str(canonical)
                for canonical, raw_model in manual_map.items()
                if str(canonical or "").strip()
                and str(raw_model or "").strip()
                and not provider_model_request_disabled(
                    config, provider_name, str(canonical), canonical_map
                )
                and _any_enabled_key_supports_model(
                    config, provider_name, enabled_indices, str(canonical), str(raw_model)
                )
            )

        variants = (models_cfg.get("provider_model_variants") or {}).get(provider_name) or {}
        if isinstance(variants, dict):
            for mid, entries in variants.items():
                mid_s = str(mid or "").strip()
                if not mid_s or not isinstance(entries, list):
                    continue
                if provider_model_disabled(config, provider_name, mid_s):
                    continue
                raw_list = [
                    str(
                        entry.get("model") or entry.get("raw_model") or ""
                        if isinstance(entry, dict)
                        else entry or ""
                    ).strip()
                    for entry in entries
                ]
                raw_list = [r for r in raw_list if r]
                if not raw_list:
                    continue
                if enabled_indices is not None and not any(
                    _any_enabled_key_supports_model(config, provider_name, enabled_indices, mid_s, r)
                    for r in raw_list
                ):
                    continue
                out.append(mid_s)

        if pcfg.get("hidden_defaults") or pcfg.get("hide_all_defaults") or pcfg.get("key_groups"):
            if alias_table is None:
                alias_table = resolve_group_alias_table(config, router=router)
            group_by_kid = _provider_key_groups_by_key_id(pcfg) if pcfg.get("key_groups") else None
            out[start:] = [
                mid
                for mid in out[start:]
                if not default_hidden(
                    config,
                    provider_name,
                    mid,
                    alias_table=alias_table,
                    group_by_kid=group_by_kid,
                    enabled_key_indices=enabled_indices,
                )
            ]

    if alias_table is None:
        alias_table = resolve_group_alias_table(config, router=router)
    out.extend(alias_table["live_by_alias"].keys())
    routes = models_cfg.get("routes") or {}
    if isinstance(routes, dict):
        out.extend(str(mid) for mid, route in routes.items() if str(mid or "").strip() and route is not None)

    client_map = models_cfg.get("client_model_map") or {}
    if isinstance(client_map, dict):
        out.extend(str(mid) for mid in client_map.keys() if str(mid or "").strip())

    return _dedupe(out)


def rebuild_models_union_snapshot(config: Dict[str, Any], router=None) -> Dict[str, Any]:
    """Rebuild the local /v1/models snapshot from saved capabilities/config.

    This never performs upstream I/O. Provider refresh paths update
    provider_model_capabilities first, then call this to publish a fast,
    persisted read model for GET /v1/models.
    """
    global _union_dirty
    with _cache_lock:
        _union_dirty = False
    models_source = str((config.get("models") or {}).get("models_source", "first_healthy_provider"))
    if models_source not in ("union", "first_healthy_provider"):
        return default_models()

    caps = ((config.get("models") or {}).get("provider_model_capabilities") or {})
    providers_cfg = config.get("providers") or {}
    alias_table = resolve_group_alias_table(config, router=router)

    if models_source == "union":
        model_ids: List[str] = []
        if isinstance(caps, dict):
            # Snapshot to avoid concurrent mutation by discovery threads.
            for provider, entry in list(caps.items()):
                provider_name = str(provider)
                pcfg = providers_cfg.get(provider_name) or {}
                if not pcfg.get("enabled", True) or not _provider_runtime_enabled(router, provider_name):
                    continue
                enabled_indices = _provider_enabled_key_indices(config, router, provider_name)
                if enabled_indices is not None and not enabled_indices:
                    continue
                if not isinstance(entry, dict):
                    continue
                # ok/pending participate normally. An error-status entry whose
                # models list survived (refresh failure keeps the last-known
                # list) still contributes — dropping it would collapse the
                # union down to manual aliases right after any rename that
                # triggers a failed re-discovery.
                if entry.get("status") not in ("ok", "pending"):
                    if not (entry.get("status") == "error" and (entry.get("models") or entry.get("canonical_map"))):
                        continue
                canonical_map = entry.get("canonical_map") or {}
                variant_map = entry.get("variant_map") or {}
                needs_default_hidden = bool(
                    pcfg.get("hidden_defaults") or pcfg.get("hide_all_defaults") or pcfg.get("key_groups")
                )
                models_cfg = config.get("models") or {}
                disabled_all = models_cfg.get("provider_model_disabled") or {}
                manual_all = models_cfg.get("provider_model_map") or {}
                has_disabled = bool(disabled_all.get(provider_name)) if isinstance(disabled_all, dict) else False
                has_manual = bool(manual_all.get(provider_name)) if isinstance(manual_all, dict) else False
                has_key_filter = enabled_indices is not None
                group_by_kid = _provider_key_groups_by_key_id(pcfg) if pcfg.get("key_groups") else None
                manual_claims = _manual_raw_claims(config, provider_name) if has_manual else {}
                if isinstance(canonical_map, dict) and canonical_map:
                    if not needs_default_hidden and not has_disabled and not has_manual and not has_key_filter:
                        model_ids.extend(str(mid) for mid in canonical_map.keys() if str(mid or "").strip())
                    else:
                        model_ids.extend(
                            str(mid)
                            for mid in canonical_map.keys()
                            if str(mid or "").strip()
                            and (
                                not has_key_filter
                                or _any_enabled_key_supports_model(
                                    config,
                                    provider_name,
                                    enabled_indices,
                                    str(mid),
                                    str(canonical_map.get(mid) or mid),
                                )
                            )
                            and (
                                not needs_default_hidden
                                or not default_hidden(
                                    config,
                                    provider_name,
                                    mid,
                                    alias_table=alias_table,
                                    group_by_kid=group_by_kid,
                                    enabled_key_indices=enabled_indices,
                                )
                            )
                            and (
                                not has_disabled
                                or canonical_model_visible(config, provider_name, str(mid), canonical_map, variant_map)
                            )
                            and (
                                not has_manual
                                or not provider_model_auto_hidden_by_manual_map(
                                    config, provider_name, str(mid), canonical_map, manual_claims=manual_claims
                                )
                            )
                        )
                else:
                    if not needs_default_hidden and not has_disabled and not has_key_filter:
                        model_ids.extend(str(mid) for mid in (entry.get("models") or []) if str(mid or "").strip())
                    else:
                        model_ids.extend(
                            str(mid)
                            for mid in (entry.get("models") or [])
                            if str(mid or "").strip()
                            and (
                                not has_key_filter
                                or _any_enabled_key_supports_model(
                                    config, provider_name, enabled_indices, str(mid), str(mid)
                                )
                            )
                            and (not has_disabled or not provider_model_disabled(config, provider_name, str(mid)))
                            and (
                                not needs_default_hidden
                                or not default_hidden(
                                    config,
                                    provider_name,
                                    mid,
                                    alias_table=alias_table,
                                    group_by_kid=group_by_kid,
                                    enabled_key_indices=enabled_indices,
                                )
                            )
                        )

        configured_ids = _configured_model_ids(config, alias_table=alias_table, router=router)
        model_ids.extend(configured_ids)
        model_ids = _dedupe(model_ids)
        if not model_ids:
            _rebuild_union_model_ids_from_capabilities(config)
            return default_models()

        payload = _models_payload_from_ids(model_ids)
        signature = _union_signature(
            config,
            models_source=models_source,
            configured_model_ids=configured_ids,
            alias_table=alias_table,
        )
        _store_models_union_snapshot(config, models_source=models_source, payload=payload, signature=signature)
        with _cache_lock:
            _cached_models_by_provider["__union__"] = payload
        _rebuild_union_model_ids_from_capabilities(config)
        return payload

    provider = None
    if router is not None and hasattr(router, "first_healthy_provider"):
        try:
            provider = router.first_healthy_provider()
        except Exception:
            provider = None
    if not provider:
        for pname, entry in (list(caps.items()) if isinstance(caps, dict) else []):
            provider_name = str(pname)
            pcfg = providers_cfg.get(provider_name) or {}
            if not (pcfg.get("enabled", True) and _provider_runtime_enabled(router, provider_name) and isinstance(entry, dict)):
                continue
            enabled_indices = _provider_enabled_key_indices(config, router, provider_name)
            if enabled_indices is not None and not enabled_indices:
                continue
            status = entry.get("status")
            has_data = bool(entry.get("models") or entry.get("canonical_map"))
            if status == "ok" or status == "stale" or (status == "error" and has_data):
                provider = provider_name
                break

    model_ids = []
    enabled_indices = _provider_enabled_key_indices(config, router, provider) if provider else None
    if provider and isinstance(caps, dict) and _provider_runtime_enabled(router, provider) and (enabled_indices is None or enabled_indices):
        entry = caps.get(provider) or {}
        _entry_status = entry.get("status") if isinstance(entry, dict) else ""
        _entry_has_data = isinstance(entry, dict) and bool(entry.get("models") or entry.get("canonical_map"))
        if isinstance(entry, dict) and (_entry_status in ("ok", "stale") or (_entry_status == "error" and _entry_has_data)):
            canonical_map = entry.get("canonical_map") or {}
            manual_claims = _manual_raw_claims(config, provider)
            model_ids.extend(
                str(mid)
                for mid in (entry.get("models") or [])
                if str(mid or "").strip()
                and _any_enabled_key_supports_model(config, provider, enabled_indices, str(mid), str(mid))
                and not provider_model_id_disabled(config, provider, str(mid), canonical_map)
                and not provider_model_auto_hidden_by_manual_map(
                    config, provider, str(mid), canonical_map, manual_claims=manual_claims
                )
            )
            if not model_ids and isinstance(canonical_map, dict) and canonical_map:
                variant_map = entry.get("variant_map") or {}
                model_ids.extend(
                    str(mid)
                    for mid in canonical_map.keys()
                    if str(mid or "").strip()
                    and _any_enabled_key_supports_model(
                        config, provider, enabled_indices, str(mid), str(canonical_map.get(mid) or mid)
                    )
                    and canonical_model_visible(config, provider, str(mid), canonical_map, variant_map)
                    and not provider_model_auto_hidden_by_manual_map(
                        config, provider, str(mid), canonical_map, manual_claims=manual_claims
                    )
                )

    if provider:
        pcfg = providers_cfg.get(provider) or {}
        if pcfg.get("hidden_defaults") or pcfg.get("hide_all_defaults") or pcfg.get("key_groups"):
            group_by_kid = _provider_key_groups_by_key_id(pcfg) if pcfg.get("key_groups") else None
            model_ids = [
                mid
                for mid in model_ids
                if not default_hidden(
                    config,
                    provider,
                    mid,
                    alias_table=alias_table,
                    group_by_kid=group_by_kid,
                    enabled_key_indices=enabled_indices,
                )
            ]
    configured_ids = _configured_model_ids(config, provider, alias_table=alias_table, router=router)
    model_ids.extend(configured_ids)
    model_ids = _dedupe(model_ids)
    if not model_ids:
        _rebuild_union_model_ids_from_capabilities(config)
        return default_models()

    payload = _models_payload_from_ids(model_ids)
    signature = _union_signature(
        config,
        models_source=models_source,
        provider=provider or "",
        configured_model_ids=configured_ids,
        alias_table=alias_table,
    )
    _store_models_union_snapshot(
        config,
        models_source=models_source,
        payload=payload,
        signature=signature,
        provider=provider or "",
    )
    if provider:
        with _cache_lock:
            _cached_models_by_provider[provider] = payload
    _rebuild_union_model_ids_from_capabilities(config)
    return payload


def models_from_capabilities(config: Dict[str, Any], router=None) -> Dict[str, Any]:
    """Return a client model list from saved capabilities/config only.

    This path intentionally performs no upstream I/O. Discovery is handled by
    startup/manual/provider refresh paths and persisted in provider capabilities.
    """
    models_source = str((config.get("models") or {}).get("models_source", "first_healthy_provider"))
    if models_source not in ("union", "first_healthy_provider"):
        return default_models()

    # Fast path: when snapshot is clean and cached, return without acquiring
    # the singleflight rebuild lock.
    if not _union_dirty:
        if models_source == "union":
            with _cache_lock:
                cached = _cached_models_by_provider.get("__union__")
            if cached:
                return cached
        else:
            provider = None
            if router is not None and hasattr(router, "first_healthy_provider"):
                try:
                    provider = router.first_healthy_provider()
                except Exception:
                    provider = None
            if provider:
                with _cache_lock:
                    cached = _cached_models_by_provider.get(provider)
                if cached:
                    return cached

    # Singleflight rebuild: if multiple /v1/models requests arrive while
    # _union_dirty is set (or cache is cold), only one thread rebuilds while
    # siblings immediately reuse the freshly published snapshot.
    with _union_rebuild_lock:
        if _union_dirty:
            return rebuild_models_union_snapshot(config, router)

        if models_source == "union":
            cache_key = "__union__"
            with _cache_lock:
                cached = _cached_models_by_provider.get(cache_key)
            if cached:
                return cached
            signature = _union_signature(config, models_source=models_source)
            payload = _snapshot_payload_if_current(config, models_source=models_source, signature=signature)
            if payload:
                with _cache_lock:
                    _cached_models_by_provider[cache_key] = payload
                _rebuild_union_model_ids_from_capabilities(config)
                return payload
            return rebuild_models_union_snapshot(config, router)

        provider = None
        if router is not None and hasattr(router, "first_healthy_provider"):
            try:
                provider = router.first_healthy_provider()
            except Exception:
                provider = None
        if not provider:
            caps = ((config.get("models") or {}).get("provider_model_capabilities") or {})
            providers_cfg = config.get("providers") or {}
            for pname, entry in (list(caps.items()) if isinstance(caps, dict) else []):
                pcfg = providers_cfg.get(str(pname)) or {}
                if pcfg.get("enabled", True) and isinstance(entry, dict) and entry.get("status") == "ok":
                    provider = str(pname)
                    break

        if provider:
            with _cache_lock:
                cached = _cached_models_by_provider.get(provider)
            if cached:
                return cached
        signature = _union_signature(config, models_source=models_source, provider=provider or "")
        payload = _snapshot_payload_if_current(
            config,
            models_source=models_source,
            signature=signature,
            provider=provider or "",
        )
        if payload:
            if provider:
                with _cache_lock:
                    _cached_models_by_provider[provider] = payload
            _rebuild_union_model_ids_from_capabilities(config)
            return payload
        return rebuild_models_union_snapshot(config, router)


def _extract_static_model_ids(entries: Any) -> List[str]:
    if not isinstance(entries, list):
        return []
    out: List[str] = []
    seen = set()
    for item in entries:
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            mid = str(item.get("id") or "").strip()
        else:
            mid = ""
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


def _provider_key_groups_by_key_id(pcfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    mapping: Dict[str, Dict[str, Any]] = {}
    for group in pcfg.get("key_groups") or []:
        if not isinstance(group, dict):
            continue
        for kid in group.get("key_ids") or []:
            kid_s = str(kid or "").strip()
            if kid_s:
                mapping[kid_s] = group
    return mapping


def _key_group_for_index(pcfg: Dict[str, Any], key_index: int) -> Optional[Dict[str, Any]]:
    groups = pcfg.get("key_groups") or []
    if not groups:
        return None
    keys = pcfg.get("keys") or []
    if key_index < 0 or key_index >= len(keys):
        return None
    fp = key_fingerprint(keys[key_index])[:10]
    return _provider_key_groups_by_key_id(pcfg).get(fp)


def provider_static_models(
    config: Dict[str, Any], provider: str, *, group_id: Optional[str] = None
) -> List[str]:
    pcfg = ((config.get("providers") or {}).get(provider) or {})
    out = _extract_static_model_ids(pcfg.get("static_models"))
    for group in pcfg.get("key_groups") or []:
        if not isinstance(group, dict):
            continue
        if group_id is None or group.get("id") == group_id:
            out.extend(_extract_static_model_ids(group.get("static_models")))
    return _dedupe(out)


def group_model_disabled(
    group: Any,
    canonical_model: str = "",
    raw_model: str = "",
    canonical_map: Optional[Dict[str, str]] = None,
) -> bool:
    if not isinstance(group, dict):
        return False
    disabled = group.get("disabled_models") or []
    if not disabled:
        return False
    disabled_lower = {str(m or "").strip().lower() for m in disabled if str(m or "").strip()}
    if not disabled_lower:
        return False
    raw_s = str(raw_model or "").strip()
    canon_s = str(canonical_model or "").strip()
    if raw_s and raw_s.lower() in disabled_lower:
        return True
    if canon_s and canon_s.lower() in disabled_lower:
        return True
    if isinstance(canonical_map, dict) and canonical_map:
        if canon_s:
            mapped = canonical_map.get(canon_s)
            if mapped is None:
                mapped = canonical_map.get(canon_s.lower())
            if mapped is not None and str(mapped or "").strip().lower() in disabled_lower:
                return True
        if raw_s:
            for canon, raw in canonical_map.items():
                if str(raw or "").strip() == raw_s and str(canon or "").strip().lower() in disabled_lower:
                    return True
    return False


def _provider_aliasable_models(config: Dict[str, Any], provider: str) -> List[Tuple[str, str]]:
    models_cfg = config.get("models") or {}
    manual_map = (models_cfg.get("provider_model_map") or {}).get(provider) or {}
    caps = (models_cfg.get("provider_model_capabilities") or {}).get(provider) or {}
    canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
    pairs: List[Tuple[str, str]] = []
    seen_canon = set()
    claimed_raws = set()

    if isinstance(manual_map, dict):
        for canon, raw in manual_map.items():
            c = str(canon or "").strip()
            r = str(raw or "").strip()
            if c and r and c not in seen_canon:
                seen_canon.add(c)
                claimed_raws.add(r)
                pairs.append((c, r))

    if isinstance(canonical_map, dict) and canonical_map:
        for canon, raw in canonical_map.items():
            c = str(canon or "").strip()
            r = str(raw or "").strip()
            if not c or not r or c in seen_canon or r in claimed_raws:
                continue
            if provider_model_auto_hidden_by_manual_map(config, provider, c, canonical_map):
                continue
            seen_canon.add(c)
            pairs.append((c, r))
    elif isinstance(caps, dict):
        for raw in caps.get("models") or []:
            r = str(raw or "").strip()
            if r and r not in seen_canon and r not in claimed_raws:
                seen_canon.add(r)
                pairs.append((r, r))

    for mid in provider_static_models(config, provider):
        if mid not in seen_canon and mid not in claimed_raws:
            seen_canon.add(mid)
            pairs.append((mid, mid))
    return pairs


def _global_non_alias_model_ids(config: Dict[str, Any]) -> set:
    reserved = set()
    models = config.get("models") or {}
    for field in ("routes", "client_model_map"):
        reserved.update(str(k) for k in (models.get(field) or {}) if str(k or "").strip())
    for field in ("provider_model_map", "provider_model_variants"):
        for mapping in (models.get(field) or {}).values():
            if isinstance(mapping, dict):
                reserved.update(str(k) for k in mapping if str(k or "").strip())
    for caps in (models.get("provider_model_capabilities") or {}).values():
        if isinstance(caps, dict):
            reserved.update(str(k) for k in (caps.get("canonical_map") or {}) if str(k or "").strip())
            reserved.update(str(k) for k in (caps.get("models") or []) if str(k or "").strip())
    for pname in (config.get("providers") or {}):
        reserved.update(provider_static_models(config, str(pname)))
    return reserved


def _alias_cache_sig(config: Dict[str, Any], *, has_batch_rules: bool = True, router=None) -> Tuple[Any, ...]:
    models_cfg = config.get("models") or {}
    caps_all = models_cfg.get("provider_model_capabilities") or {}
    manual_all = models_cfg.get("provider_model_map") or {}
    disabled_all = models_cfg.get("provider_model_disabled") or {}
    prov_sigs = []
    disabled_sigs = []
    for pname, pcfg in (config.get("providers") or {}).items():
        if not isinstance(pcfg, dict):
            continue
        raw_aliases = pcfg.get("group_aliases") or ()
        raw_groups = pcfg.get("key_groups") or ()
        has_prov_rules = bool(raw_aliases or raw_groups or pcfg.get("hide_all_defaults"))
        if not has_batch_rules and not has_prov_rules:
            continue
        caps = caps_all.get(pname) if isinstance(caps_all, dict) else {}
        cmap = caps.get("canonical_map") if isinstance(caps, dict) else {}
        manual = manual_all.get(pname) if isinstance(manual_all, dict) else {}
        if has_prov_rules:
            groups = tuple(
                (
                    str(g.get("id") or ""),
                    tuple(str(k) for k in (g.get("key_ids") or ())),
                    str(g.get("alias_prefix") or ""),
                    str(g.get("alias_suffix") or ""),
                    bool(g.get("hide_default")),
                    tuple(str(m) for m in (g.get("disabled_models") or ())),
                    tuple(str(m.get("id") if isinstance(m, dict) else m or "") for m in (g.get("static_models") or ())),
                )
                for g in raw_groups if isinstance(g, dict)
            )
            aliases = tuple(
                (str(r.get("raw_model") or ""), str(r.get("group_id") or ""), str(r.get("alias") or ""))
                for r in raw_aliases if isinstance(r, dict)
            )
            prov_sigs.append((
                str(pname),
                bool(pcfg.get("enabled", True)),
                len(pcfg.get("keys") or ()),
                bool(pcfg.get("hide_all_defaults")),
                aliases,
                groups,
                tuple(_extract_static_model_ids(pcfg.get("static_models"))),
                len(manual) if isinstance(manual, dict) else 0,
                len(cmap) if isinstance(cmap, dict) else 0,
            ))
            d = disabled_all.get(pname) if isinstance(disabled_all, dict) else None
            if isinstance(d, dict) and d:
                disabled_sigs.append((str(pname), frozenset(str(k) for k, v in d.items() if v)))
        else:
            # Batch rules check global collisions against other providers' models.
            prov_sigs.append((
                str(pname),
                len(manual) if isinstance(manual, dict) else 0,
                len(cmap) if isinstance(cmap, dict) else 0,
                len(pcfg.get("static_models") or ()),
            ))
    return (
        id(config),
        _config_version,
        _models_version,
        has_batch_rules,
        _router_runtime_disabled_sig(config, router),
        tuple(prov_sigs),
        tuple(disabled_sigs),
    )


def resolve_group_alias_table(config: Dict[str, Any], *, router=None) -> Dict[str, Any]:
    providers_cfg = config.get("providers") or {}
    if not isinstance(providers_cfg, dict) or not providers_cfg:
        return _EMPTY_ALIAS_TABLE
    has_any = False
    has_batch_rules = False
    for pcfg in providers_cfg.values():
        if not isinstance(pcfg, dict):
            continue
        if pcfg.get("group_aliases"):
            has_any = True
        for grp in pcfg.get("key_groups") or []:
            if isinstance(grp, dict) and (
                str(grp.get("alias_prefix") or "").strip() or str(grp.get("alias_suffix") or "").strip()
            ):
                has_any = True
                has_batch_rules = True
                break
        if has_batch_rules:
            break
    if not has_any:
        return _EMPTY_ALIAS_TABLE

    sig = _alias_cache_sig(config, has_batch_rules=has_batch_rules, router=router)
    with _cache_lock:
        cached = _alias_table_cache.get(sig)
        if cached is not None:
            return cached

    models_cfg = config.get("models") or {}
    all_caps = models_cfg.get("provider_model_capabilities") or {}
    entries: List[Tuple[str, str, str, frozenset, str, str]] = []
    by_alias: Dict[str, Tuple[str, str, frozenset, str, str]] = {}
    live_by_alias: Dict[str, str] = {}
    live_group_raws = set()
    explicit_slots = set()
    conflicts: List[Dict[str, str]] = []

    # Pass 1: explicit per-model group_aliases
    for pname, pcfg in providers_cfg.items():
        if not isinstance(pcfg, dict) or not pcfg.get("group_aliases"):
            continue
        provider = str(pname)
        group_map = {
            str(g["id"]): g
            for g in (pcfg.get("key_groups") or [])
            if isinstance(g, dict) and g.get("id")
        }
        caps = (all_caps.get(provider) or {}) if isinstance(all_caps, dict) else {}
        canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
        keys = pcfg.get("keys") or []
        enabled = bool(pcfg.get("enabled", True)) and _provider_runtime_enabled(router, provider)
        enabled_indices = _provider_enabled_key_indices(config, router, provider)
        enabled_set = set(enabled_indices) if enabled_indices is not None else None
        for row in pcfg.get("group_aliases") or []:
            if not isinstance(row, dict):
                continue
            alias = str(row.get("alias") or "").strip()
            raw = str(row.get("raw_model") or "").strip()
            gid = str(row.get("group_id") or "").strip()
            if not alias or not raw or not gid:
                continue
            group = group_map.get(gid)
            ids = frozenset(str(kid) for kid in (group.get("key_ids") or []) if str(kid or "").strip()) if group else frozenset()
            explicit_slots.add((provider, gid, raw))
            item = (alias, provider, raw, ids, gid, "explicit")
            entries.append(item)
            if alias not in by_alias:
                by_alias[alias] = (provider, raw, ids, gid, "explicit")
            if (
                enabled
                and group is not None
                and not provider_model_id_disabled(config, provider, raw, canonical_map)
                and not provider_model_disabled(config, provider, alias)
                and not group_model_disabled(group, alias, raw, canonical_map)
                and any(
                    (enabled_set is None or i in enabled_set)
                    and key_fingerprint(key)[:10] in ids
                    and key_supports_provider_model(config, provider, i, alias, raw) is not False
                    for i, key in enumerate(keys)
                )
            ):
                if alias not in live_by_alias:
                    live_by_alias[alias] = provider
                live_group_raws.add((provider, gid, raw))

    # Pass 2: declarative batch prefix/suffix rules on groups
    if has_batch_rules:
        reserved = _global_non_alias_model_ids(config) | set(by_alias.keys())
        for pname, pcfg in providers_cfg.items():
            provider = str(pname)
            if not isinstance(pcfg, dict) or not pcfg.get("enabled", True) or not _provider_runtime_enabled(router, provider):
                continue
            enabled_indices = _provider_enabled_key_indices(config, router, provider)
            if enabled_indices is not None and not enabled_indices:
                continue
            enabled_set = set(enabled_indices) if enabled_indices is not None else None
            groups = pcfg.get("key_groups") or []
            if not groups:
                continue
            keys = pcfg.get("keys") or []
            caps = (all_caps.get(provider) or {}) if isinstance(all_caps, dict) else {}
            canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
            aliasable = None
            for group in groups:
                if not isinstance(group, dict):
                    continue
                gid = str(group.get("id") or "").strip()
                prefix = str(group.get("alias_prefix") or "").strip()
                suffix = str(group.get("alias_suffix") or "").strip()
                if not gid or not (prefix or suffix):
                    continue
                ids = frozenset(str(kid) for kid in (group.get("key_ids") or []) if str(kid or "").strip())
                if not ids:
                    continue
                g_key_indices = [
                    i for i, key in enumerate(keys)
                    if (enabled_set is None or i in enabled_set) and key_fingerprint(key)[:10] in ids
                ]
                if not g_key_indices:
                    continue
                if aliasable is None:
                    aliasable = _provider_aliasable_models(config, provider)
                for canonical_name, raw_model in aliasable:
                    if (provider, gid, raw_model) in explicit_slots:
                        continue
                    if provider_model_id_disabled(config, provider, raw_model, canonical_map):
                        continue
                    if group_model_disabled(group, canonical_name, raw_model, canonical_map):
                        continue
                    if not any(
                        key_supports_provider_model(config, provider, i, canonical_name, raw_model) is not False
                        for i in g_key_indices
                    ):
                        continue
                    candidate = f"{prefix}{canonical_name}{suffix}"
                    if not candidate or candidate in (canonical_name, raw_model) or not _ALIAS_ID_RE.fullmatch(candidate):
                        conflicts.append({
                            "provider": provider,
                            "group_id": gid,
                            "raw_model": raw_model,
                            "canonical_model": canonical_name,
                            "candidate_alias": candidate,
                            "reason": "invalid",
                        })
                        continue
                    if provider_model_disabled(config, provider, candidate):
                        continue
                    if candidate in reserved:
                        conflicts.append({
                            "provider": provider,
                            "group_id": gid,
                            "raw_model": raw_model,
                            "canonical_model": canonical_name,
                            "candidate_alias": candidate,
                            "reason": "collision",
                        })
                        continue
                    reserved.add(candidate)
                    item = (candidate, provider, raw_model, ids, gid, "rule")
                    entries.append(item)
                    by_alias[candidate] = (provider, raw_model, ids, gid, "rule")
                    live_by_alias[candidate] = provider
                    live_group_raws.add((provider, gid, raw_model))

    result = {
        "entries": tuple(entries),
        "by_alias": by_alias,
        "live_by_alias": live_by_alias,
        "live_group_raws": frozenset(live_group_raws),
        "live_provider_raws": frozenset((p, r) for (p, _gid, r) in live_group_raws),
        "conflicts": tuple(conflicts),
    }
    with _cache_lock:
        if len(_alias_table_cache) >= 32:
            _alias_table_cache.clear()
        _alias_table_cache[sig] = result
    return result


def is_group_alias(config: Dict[str, Any], name: str) -> bool:
    return bool(name) and name in resolve_group_alias_table(config)["by_alias"]


def group_excludes_default(config: Dict[str, Any], provider: str, group_id: str, raw_model: str) -> bool:
    if not provider or not group_id or not raw_model:
        return False
    pcfg = (config.get("providers") or {}).get(provider) or {}
    group = next(
        (g for g in (pcfg.get("key_groups") or []) if isinstance(g, dict) and g.get("id") == group_id),
        None,
    )
    if not group or not group.get("hide_default"):
        return False
    return (provider, group_id, raw_model) in resolve_group_alias_table(config)["live_group_raws"]


def group_aliases(config):
    for alias, provider, raw, ids, _gid, _src in resolve_group_alias_table(config)["entries"]:
        yield alias, provider, raw, set(ids)


def live_group_aliases(config):
    for alias, provider in resolve_group_alias_table(config)["live_by_alias"].items():
        yield alias, provider


def default_hidden(config, provider, name, *, alias_table=None, group_by_kid=None, enabled_key_indices=None):
    if not provider or not name:
        return False
    pcfg = (config.get("providers") or {}).get(provider) or {}
    hidden = pcfg.get("hidden_defaults")
    hide_all = bool(pcfg.get("hide_all_defaults"))
    groups = pcfg.get("key_groups") or ()
    if not hidden and not hide_all and not groups:
        return False
    models = config.get("models") or {}
    manual = (models.get("provider_model_map") or {}).get(provider) or {}
    caps = (models.get("provider_model_capabilities") or {}).get(provider) or {}
    canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
    raw = manual.get(name, (canonical_map or {}).get(name, name))
    if hidden and raw in hidden:
        return True
    if alias_table is None:
        alias_table = resolve_group_alias_table(config)
    if hide_all:
        live_provider_raws = alias_table.get("live_provider_raws")
        if live_provider_raws is not None:
            if (provider, raw) in live_provider_raws:
                return True
        elif any(p == provider and r == raw for (p, _gid, r) in alias_table["live_group_raws"]):
            return True
    keys = pcfg.get("keys") or ()
    if groups and keys:
        variants = (models.get("provider_model_variants") or {}).get(provider) or {}
        if isinstance(variants, dict) and (name in variants or str(name).lower() in variants):
            raw_candidates = resolve_provider_model_candidates(config, provider, name)
        else:
            raw_candidates = (raw,)
        if group_by_kid is None:
            group_by_kid = _provider_key_groups_by_key_id(pcfg)
        live_raws = alias_table["live_group_raws"]
        enabled_set = set(enabled_key_indices) if enabled_key_indices is not None else None
        any_default_server = False
        for idx, key in enumerate(keys):
            if enabled_set is not None and idx not in enabled_set:
                continue
            grp = group_by_kid.get(key_fingerprint(key)[:10])
            gid = grp.get("id") if grp else ""
            for cand_raw in raw_candidates:
                if grp and grp.get("hide_default") and (provider, gid, cand_raw) in live_raws:
                    continue
                if key_supports_provider_model(config, provider, idx, name, cand_raw) is not False:
                    any_default_server = True
                    break
            if any_default_server:
                break
        if not any_default_server:
            return True
    return False


def client_key_model_catalog(config: Dict[str, Any], router=None) -> Dict[str, Any]:
    """Provider-grouped catalog for the client-key model-scope picker.

    Each provider group holds
    its discovered canonicals plus configured maps/variants/static models; ids
    owned by no single provider (routes, client_model_map) stay in ``models``
    only and the picker shows them in a separate "other" group.
    """
    payload = models_from_capabilities(config, router)
    all_ids = [
        str(item.get("id") or "").strip()
        for item in (payload.get("data") or [])
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    ]
    alias_table = resolve_group_alias_table(config, router=router)
    aliases = {}
    for alias, provider in alias_table["live_by_alias"].items():
        aliases.setdefault(provider, set()).add(alias)
    visible = set(all_ids)
    models_cfg = config.get("models") or {}
    providers_cfg = config.get("providers") or {}
    caps = models_cfg.get("provider_model_capabilities") or {}
    manual_maps = models_cfg.get("provider_model_map") or {}
    variant_maps = models_cfg.get("provider_model_variants") or {}
    providers: List[Dict[str, Any]] = []
    for name, pcfg in providers_cfg.items():
        pname = str(name)
        runtime_on = bool((pcfg or {}).get("enabled", True)) and _provider_runtime_enabled(router, pname)
        enabled_indices = _provider_enabled_key_indices(config, router, pname)
        if enabled_indices is not None and not enabled_indices:
            runtime_on = False
        ids: List[str] = []
        if runtime_on:
            entry = caps.get(pname) if isinstance(caps, dict) else None
            canonical_map = (entry.get("canonical_map") or {}) if isinstance(entry, dict) else {}
            if isinstance(entry, dict):
                ids.extend(
                    str(mid)
                    for mid in canonical_map.keys()
                    if _any_enabled_key_supports_model(
                        config, pname, enabled_indices, str(mid), str(canonical_map.get(mid) or mid)
                    )
                )
                if not ids:
                    ids.extend(
                        str(mid)
                        for mid in (entry.get("models") or [])
                        if _any_enabled_key_supports_model(config, pname, enabled_indices, str(mid), str(mid))
                    )
            manual = manual_maps.get(pname) if isinstance(manual_maps, dict) else {}
            if isinstance(manual, dict):
                ids.extend(
                    str(mid)
                    for mid, raw in manual.items()
                    if _any_enabled_key_supports_model(config, pname, enabled_indices, str(mid), str(raw or mid))
                )
            variants = variant_maps.get(pname) if isinstance(variant_maps, dict) else {}
            if isinstance(variants, dict):
                ids.extend(str(mid) for mid in variants.keys())
            ids.extend(
                mid
                for mid in provider_static_models(config, pname)
                if _any_enabled_key_supports_model(config, pname, enabled_indices, mid, mid)
            )
        providers.append({
            "name": pname,
            "enabled": runtime_on,
            "models": (
                [
                    mid
                    for mid in _dedupe(ids)
                    if mid in visible
                    and not default_hidden(
                        config,
                        pname,
                        mid,
                        alias_table=alias_table,
                        enabled_key_indices=enabled_indices,
                    )
                ]
                + sorted(aliases.get(pname, ()))
            ) if runtime_on else [],
        })
    return {"providers": providers, "models": all_ids}


def to_anthropic_models(data):
    anth_models = []
    for m in _extract_model_items(data):
        mid = m.get("id") or m.get("model") or m.get("name") or ""
        if not mid:
            continue
        display = m.get("display_name") or m.get("name") or mid
        anth_models.append({"type": "model", "id": mid, "display_name": display, "created_at": _created_at_from_model(m)})

    return {
        "data": anth_models,
        "has_more": False,
        "first_id": anth_models[0]["id"] if anth_models else "",
        "last_id": anth_models[-1]["id"] if anth_models else "",
    }


def merge_similar_models(union_map: dict, auto_provider_map: dict) -> None:
    # Conservative by design: model names are only merged during parsing when
    # they normalize to the same exact lowercase id or safe vendor/model suffix.
    # Substring-based merging can route unrelated provider models together.
    _ = auto_provider_map
    global _union_model_id_set
    _union_model_id_set = set(union_map.keys())


def resolve_provider_model(config: Dict[str, Any], provider: str, canonical_model: str) -> str:
    return resolve_provider_model_candidates(config, provider, canonical_model)[0]


# ---------------------------------------------------------------------------
# Canonical → raw model resolution (per-provider isolated)
#
# All lookups below are scoped to a single provider via two-level nesting:
#   config["models"]["provider_model_map"][provider][canonical] = raw_model
# Provider A renaming model "x" to "y" never affects provider B's "x".
#
# Resolution priority (first non-empty result wins):
#   1. provider_model_variants[provider][canonical]   — 1:many, priority-ordered
#   2. key-level manual map (key config "models" dict)
#   3. provider_model_map[provider][canonical]        — 1:1 manual rename
#   4. key-level discovered capabilities
#   5. provider_model_capabilities[provider].canonical_map[canonical] — auto-discovered
#   6. fallback: return [canonical_model] unchanged
#
# Model refresh (fetch_upstream_models) only writes provider_model_capabilities
# and provider_key_model_capabilities. It never overwrites user modifications:
#   - provider_model_map        (renames)      — preserved across refreshes
#   - provider_model_disabled   (disables)     — preserved across refreshes
#   - provider_model_variants   (variants)     — preserved across refreshes
#   - providers[*].static_models (static list)  — preserved across refreshes
#
# The /v1/models listing (rebuild_models_union_snapshot) re-applies all user
# modifications on top of the refreshed canonical_map, so disables/renames/
# variants stay in effect even after a model list update.
# ---------------------------------------------------------------------------
def resolve_provider_model_candidates(
    config: Dict[str, Any], provider: str, canonical_model: str
) -> List[str]:
    variants = (
        ((config.get("models") or {}).get("provider_model_variants") or {}).get(provider) or {}
    )
    raw_variants = variants.get(canonical_model) if isinstance(variants, dict) else None
    if raw_variants is None and isinstance(variants, dict):
        raw_variants = variants.get(str(canonical_model or "").lower())
    if isinstance(raw_variants, list):
        parsed = []
        for index, entry in enumerate(raw_variants):
            if isinstance(entry, str):
                raw_model = entry.strip()
                priority = 0
            elif isinstance(entry, dict):
                raw_model = str(entry.get("model") or entry.get("raw_model") or "").strip()
                try:
                    priority = int(entry.get("priority") or 0)
                except (TypeError, ValueError):
                    priority = 0
            else:
                continue
            if raw_model:
                parsed.append((raw_model, priority, index))
        parsed.sort(key=lambda item: (-item[1], item[2]))
        ordered = _dedupe([item[0] for item in parsed])
        if ordered:
            return _dedupe(
                ordered
                + _key_manual_raw_models(config, provider, canonical_model)
                + _key_discovered_raw_models(config, provider, canonical_model)
            )

    key_manual_models = _key_manual_raw_models(config, provider, canonical_model)
    if key_manual_models:
        return key_manual_models

    manual_map = ((config.get("models") or {}).get("provider_model_map") or {}).get(provider) or {}
    if canonical_model in manual_map:
        return [str(manual_map[canonical_model])]

    key_discovered_models = _key_discovered_raw_models(config, provider, canonical_model)
    if key_discovered_models:
        return key_discovered_models

    caps = ((config.get("models") or {}).get("provider_model_capabilities") or {}).get(provider) or {}
    if isinstance(caps, dict):
        canonical_map = caps.get("canonical_map") or {}
        variant_map = caps.get("variant_map") or {}
        primary = ""
        if canonical_model in canonical_map:
            primary = str(canonical_map[canonical_model])
        else:
            lower_model = str(canonical_model or "").lower()
            if lower_model in canonical_map:
                primary = str(canonical_map[lower_model])
        candidates: List[str] = []
        if primary:
            candidates.append(primary)
        # Aggregator vendor copies of the same base model: after the primary,
        # every still-enabled sibling becomes a failover candidate (1-to-many).
        raws = variant_map.get(str(canonical_model or "")) or variant_map.get(
            str(canonical_model or "").lower()
        ) or []
        for raw in raws:
            raw = str(raw or "").strip()
            if raw and raw not in candidates:
                candidates.append(raw)
        candidates = [raw for raw in candidates if not provider_model_disabled(config, provider, raw)]
        if candidates:
            return candidates

    return [canonical_model]


def _key_manual_raw_models(
    config: Dict[str, Any], provider: str, canonical_model: str
) -> List[str]:
    pcfg = ((config.get("providers") or {}).get(provider) or {})
    canonical = str(canonical_model or "")
    lower = canonical.lower()
    raw_models = []
    for entry in pcfg.get("keys") or []:
        if not isinstance(entry, dict):
            continue
        models = entry.get("models") if "models" in entry else entry.get("model_map")
        if not isinstance(models, dict):
            continue
        raw = models.get(canonical)
        if raw is None:
            raw = models.get(lower)
        raw = str(raw or "").strip()
        if raw:
            raw_models.append(raw)
    return _dedupe(raw_models)


def _key_discovered_raw_models(
    config: Dict[str, Any], provider: str, canonical_model: str
) -> List[str]:
    provider_caps = (
        ((config.get("models") or {}).get("provider_key_model_capabilities") or {}).get(provider) or {}
    )
    raw_models = []
    for entry in provider_caps.values() if isinstance(provider_caps, dict) else []:
        if not isinstance(entry, dict) or entry.get("status") not in ("ok", "stale"):
            continue
        canonical_map = entry.get("canonical_map") or {}
        raw = canonical_map.get(canonical_model)
        if raw is None:
            raw = canonical_map.get(str(canonical_model or "").lower())
        raw = str(raw or "").strip()
        if raw:
            raw_models.append(raw)
    return _dedupe(raw_models)


def resolve_key_provider_model(
    config: Dict[str, Any],
    provider: str,
    key_index: int,
    canonical_model: str,
) -> str:
    """Resolve the raw upstream id that ONE specific key's own catalog maps
    the canonical model to.

    Probe/patrol paths must send each key the raw id THIS key recognizes —
    keys of one provider can carry different catalogs (per-key model maps,
    per-key discovered /v1/models), while the provider-level resolution
    prefers the first key's raw. Returns "" when this key contributes no
    key-level mapping, in which case callers fall back to the provider-level
    resolution.

    Priority (scoped to one key, mirrors resolve_provider_model_candidates):
      1. key entry "models" dict (manual canonical→raw)
      2. provider_key_model_capabilities[provider][fingerprint].canonical_map
    """
    keys = (((config.get("providers") or {}).get(provider) or {}).get("keys") or [])
    if key_index < 0 or key_index >= len(keys):
        return ""
    canonical = str(canonical_model or "").strip()
    if not canonical:
        return ""
    lower = canonical.lower()

    entry = keys[key_index]
    if isinstance(entry, dict):
        models = entry.get("models") if "models" in entry else entry.get("model_map")
        if isinstance(models, dict) and models:
            raw = models.get(canonical)
            if raw is None:
                raw = models.get(lower)
            raw = str(raw or "").strip()
            if raw:
                return raw

    fingerprint = key_fingerprint(entry)
    provider_caps = (
        ((config.get("models") or {}).get("provider_key_model_capabilities") or {}).get(provider) or {}
    )
    capability = provider_caps.get(fingerprint) if isinstance(provider_caps, dict) else None
    if isinstance(capability, dict) and capability.get("status") in ("ok", "stale"):
        canonical_map = capability.get("canonical_map") or {}
        raw = canonical_map.get(canonical)
        if raw is None:
            raw = canonical_map.get(lower)
        if raw is None and _normalized_intersection(canonical, canonical_map.keys()):
            for map_canonical, map_raw in canonical_map.items():
                if lower in _normalized_variants(map_canonical):
                    raw = map_raw
                    break
        raw = str(raw or "").strip()
        if raw:
            return raw
    return ""


# ---------------------------------------------------------------------------
# Key-level model whitelist check
#
# When a key has a "models" field (dict or list), only models in that
# whitelist are allowed for the key.  The dict form maps canonical→raw
# and the list form is a set of raw model ids.
#
# If the canonical model was renamed (provider_model_map), the whitelist
# may have been configured with the *original* raw model id.  To avoid
# falsely rejecting a renamed model, the dict-form lookup falls back to
# searching by provider_model (raw) when the canonical key is not found.
# ---------------------------------------------------------------------------
@lru_cache(maxsize=4096)
def _normalized_variants_cached(mid_str: str) -> frozenset:
    _best, candidates = normalize_model_id("", mid_str)
    out = {str(candidate or "").lower() for candidate in candidates}
    stripped = mid_str.strip()
    if stripped:
        out.add(stripped.lower())
    return frozenset(out)


def _normalized_variants(mid: str) -> frozenset:
    """Return the normalize-model-id variants (prefix-stripped, lower) as a cached frozenset."""
    return _normalized_variants_cached(str(mid or ""))


def _normalized_intersection(value: str, candidates) -> bool:
    """Whether any normalized variant of value appears in the candidate set."""
    if not candidates:
        return False
    value_variants = _normalized_variants(value)
    for candidate in candidates:
        if value_variants & _normalized_variants(candidate):
            return True
    return False


def key_supports_provider_model(
    config: Dict[str, Any],
    provider: str,
    key_index: int,
    canonical_model: str,
    provider_model: str,
) -> Optional[bool]:
    """Return True/False for known key capability, or None when unknown."""
    keys = (((config.get("providers") or {}).get(provider) or {}).get("keys") or [])
    if key_index < 0 or key_index >= len(keys):
        return False
    entry = keys[key_index]

    pcfg = ((config.get("providers") or {}).get(provider) or {})
    prov_caps = ((config.get("models") or {}).get("provider_model_capabilities") or {}).get(provider) or {}
    prov_canonical_map = prov_caps.get("canonical_map") if isinstance(prov_caps, dict) else {}
    group = _key_group_for_index(pcfg, key_index)
    if group and group_model_disabled(group, canonical_model, provider_model, prov_canonical_map):
        return False

    # ``static_models`` is an administrator assertion that discovery or a
    # key-specific catalog is incomplete.  It must therefore be checked before
    # an explicit key ``models`` filter; otherwise every key is rejected before
    # the static fallback can be attempted, producing a misleading no-candidate
    # result for the exact case static models are intended to cover.
    global_static = set(_extract_static_model_ids(pcfg.get("static_models")))
    canon_s = str(canonical_model or "").strip()
    raw_s = str(provider_model or "").strip()
    if canon_s in global_static or raw_s in global_static:
        return True
    other_group_only_static = False
    if group:
        group_static = set(_extract_static_model_ids(group.get("static_models")))
        if canon_s in group_static or raw_s in group_static:
            return True
        other_group_static = set()
        for grp in pcfg.get("key_groups") or []:
            if isinstance(grp, dict) and grp.get("id") != group.get("id"):
                other_group_static.update(_extract_static_model_ids(grp.get("static_models")))
        if canon_s in other_group_static or raw_s in other_group_static:
            other_group_only_static = True

    if isinstance(entry, dict):
        models = entry.get("models") if "models" in entry else entry.get("model_map")
        if isinstance(models, dict) and models:
            canonical = str(canonical_model or "")
            expected = models.get(canonical)
            if expected is None:
                expected = models.get(canonical.lower())
            # Fallback: the key whitelist may have been configured using the
            # raw upstream model id (before a manual rename changed the
            # canonical).  If the canonical lookup misses, try the raw
            # provider_model so that renaming a model does not silently
            # break a key that was previously allowed.
            if expected is None:
                expected = models.get(str(provider_model or ""))
            if expected is None:
                expected = models.get(str(provider_model or "").lower())
            if expected is None:
                # P2: whitelist VALUES are the exact raw ids the key may see.
                # If the current raw is explicitly listed (whatever the
                # canonical key is now), the key supports it.
                if _normalized_intersection(str(provider_model or ""), models.values()):
                    return True
                # P2: normalized match over whitelist keys too (prefix/case
                # variants of the canonical, e.g. after a vendor-prefix rename).
                if _normalized_intersection(canonical, models.keys()):
                    expected = models.get(canonical)
                    if expected is None:
                        for k, v in models.items():
                            if canonical.strip().lower() in _normalized_variants(k):
                                expected = v
                                break
                    if expected is not None:
                        return str(expected or "").strip() == str(provider_model or "").strip()
                return False
            return str(expected or "").strip() == str(provider_model or "").strip()
        if isinstance(models, list) and models:
            known = {str(model or "").strip() for model in models}
            if str(provider_model or "").strip() in known:
                return True
            # P2: prefix/case variants (e.g. whitelist stores short ids, the
            # route resolved a vendor-prefixed raw).
            return _normalized_intersection(str(provider_model or ""), known)

    fingerprint = key_fingerprint(entry)
    provider_caps = (
        ((config.get("models") or {}).get("provider_key_model_capabilities") or {}).get(provider) or {}
    )
    capability = provider_caps.get(fingerprint) if isinstance(provider_caps, dict) else None
    if isinstance(capability, dict) and capability.get("status") in ("ok", "stale"):
        raw_models = {
            str(model or "").strip() for model in capability.get("models") or []
        }
        if str(provider_model or "").strip() in raw_models:
            return True
        # P2: catalog variants may be stored as short ids while the route
        # resolved a vendor-prefixed raw id (and vice versa).
        if _normalized_intersection(str(provider_model or ""), raw_models):
            return True
        canonical_map = capability.get("canonical_map") or {}
        expected = canonical_map.get(canonical_model)
        if expected is None:
            expected = canonical_map.get(str(canonical_model or "").lower())
        if expected is not None:
            return str(expected or "").strip() == str(provider_model or "").strip()
        # P2: normalized canonical keys (prefix/case variants after renames).
        if _normalized_intersection(canonical_model, canonical_map.keys()):
            for k, v in canonical_map.items():
                if str(canonical_model or "").lower() in _normalized_variants(k):
                    return str(v or "").strip() == str(provider_model or "").strip()
        return str(provider_model or "").strip() in raw_models
    if other_group_only_static:
        if isinstance(prov_caps, dict) and prov_caps.get("status") in ("ok", "stale"):
            raw_set = {str(m or "").strip() for m in (prov_caps.get("models") or [])}
            if raw_s in raw_set or canon_s in (prov_canonical_map or {}):
                return True
        return False
    return None


def provider_has_declared_model(
    config: Dict[str, Any], provider: str, canonical_model: str
) -> bool:
    """Return whether configuration or a healthy snapshot explicitly declares a model.

    Unlike :func:`provider_supports_model`, this never falls back to
    ``assume_supports_unknown_models``.  It is used when augmenting an explicit
    model route so only providers with concrete evidence (manual map, variant,
    static model, or discovered canonical map) are added.
    """
    model = str(canonical_model or "").strip()
    if not model:
        return False
    models_cfg = config.get("models") or {}
    caps = (models_cfg.get("provider_model_capabilities") or {}).get(provider)
    canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}
    if provider_model_request_disabled(config, provider, model, canonical_map):
        return False

    manual_map = (models_cfg.get("provider_model_map") or {}).get(provider) or {}
    if isinstance(manual_map, dict) and (model in manual_map or model.lower() in manual_map):
        return True

    variants = (models_cfg.get("provider_model_variants") or {}).get(provider) or {}
    raw_variants = variants.get(model) if isinstance(variants, dict) else None
    if raw_variants is None and isinstance(variants, dict):
        raw_variants = variants.get(model.lower())
    if isinstance(raw_variants, list) and any(
        str(
            entry.get("model") or entry.get("raw_model") or ""
            if isinstance(entry, dict)
            else entry or ""
        ).strip()
        for entry in raw_variants
    ):
        return True

    pcfg = ((config.get("providers") or {}).get(provider) or {})
    for model_id in provider_static_models(config, provider):
        if model_id in (model, model.lower()):
            return True

    if isinstance(caps, dict) and caps.get("status") == "ok":
        canonical_map = canonical_map or {}
        if provider_model_auto_hidden_by_manual_map(config, provider, model, canonical_map):
            return False
        return model in canonical_map or model.lower() in canonical_map
    return False


def find_providers_for_model(
    config: Dict[str, Any], canonical_model: str
) -> List[Dict[str, Any]]:
    """Find all providers that can serve *canonical_model*.

    Returns a list of dicts, each containing:
    - ``provider``: provider name
    - ``raw_model``: the upstream model id to use
    - ``match_type``: ``"exact"`` (found in canonical_map), ``"manual"``
      (found in provider_model_map), or ``"fuzzy"`` (normalised match)

    This is the reverse lookup that powers the Dashboard's "auto-infer"
    button: given a client-requested model name, discover which providers
    already have an equivalent upstream model.
    """
    if not canonical_model:
        return []
    model = str(canonical_model).strip()
    lower_model = model.lower()
    safe_model = _safe_model_id(model)

    models_cfg = config.get("models") or {}
    caps = models_cfg.get("provider_model_capabilities") or {}
    manual_maps = models_cfg.get("provider_model_map") or {}

    results: List[Dict[str, Any]] = []
    seen_providers: set = set()

    # 1. Check manual provider_model_map first (highest priority)
    for provider, pmap in manual_maps.items():
        if not isinstance(pmap, dict):
            continue
        if model in pmap or lower_model in pmap:
            raw = str(pmap.get(model) or pmap.get(lower_model) or "")
            if raw:
                results.append({"provider": str(provider), "raw_model": raw, "match_type": "manual"})
                seen_providers.add(str(provider))

    # 2. Check discovered canonical_map (exact match)
    for provider, entry in list(caps.items()):
        provider = str(provider)
        if provider in seen_providers:
            continue
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            continue
        canonical_map = entry.get("canonical_map") or {}
        if not isinstance(canonical_map, dict):
            continue
        raw = canonical_map.get(model) or canonical_map.get(lower_model)
        if raw:
            results.append({"provider": provider, "raw_model": str(raw), "match_type": "exact"})
            seen_providers.add(provider)

    # 3. Fuzzy matching: normalise both sides and compare
    if safe_model:
        for provider, entry in list(caps.items()):
            provider = str(provider)
            if provider in seen_providers:
                continue
            if not isinstance(entry, dict) or entry.get("status") != "ok":
                continue
            canonical_map = entry.get("canonical_map") or {}
            if not isinstance(canonical_map, dict):
                continue
            for canon, raw in canonical_map.items():
                if _safe_model_id(str(canon)) == safe_model:
                    results.append({"provider": provider, "raw_model": str(raw), "match_type": "fuzzy"})
                    seen_providers.add(provider)
                    break

    return results


def infer_model_mapping(
    config: Dict[str, Any], canonical_model: str
) -> Dict[str, str]:
    """Infer a ``{provider: raw_model}`` mapping for *canonical_model*.

    Convenience wrapper around :func:`find_providers_for_model` that returns
    a simple dict suitable for direct insertion into ``provider_model_map``.
    """
    return {
        entry["provider"]: entry["raw_model"]
        for entry in find_providers_for_model(config, canonical_model)
    }


def provider_supports_model(
    config: Dict[str, Any],
    provider: str,
    canonical_model: str,
    *,
    manual_filter_active: bool = False,
) -> bool:
    _ = manual_filter_active
    if not canonical_model:
        return True

    models_cfg = config.get("models") or {}
    manual_map = (models_cfg.get("provider_model_map") or {}).get(provider) or {}
    caps = (models_cfg.get("provider_model_capabilities") or {}).get(provider)
    canonical_map = caps.get("canonical_map") if isinstance(caps, dict) else {}

    raw_model = manual_map.get(canonical_model) if isinstance(manual_map, dict) else None
    if raw_model is None and isinstance(manual_map, dict):
        raw_model = manual_map.get(str(canonical_model).lower())
    raw_model = str(raw_model or "").strip()
    if raw_model:
        return bool(raw_model) and not provider_model_request_disabled(
            config, provider, canonical_model, canonical_map
        )

    if isinstance(caps, dict) and not canonical_model_visible(
        config, provider, canonical_model, canonical_map or {}, caps.get("variant_map") or {}
    ):
        return False

    variants = (models_cfg.get("provider_model_variants") or {}).get(provider) or {}
    raw_variants = variants.get(canonical_model) if isinstance(variants, dict) else None
    if raw_variants is None and isinstance(variants, dict):
        raw_variants = variants.get(str(canonical_model).lower())
    if isinstance(raw_variants, list) and any(
        str(
            entry.get("model") or entry.get("raw_model") or ""
            if isinstance(entry, dict)
            else entry or ""
        ).strip()
        for entry in raw_variants
    ):
        return True

    pcfg = ((config.get("providers") or {}).get(provider) or {})
    for model_id in provider_static_models(config, provider):
        if model_id in (canonical_model, str(canonical_model).lower()):
            return True

    if isinstance(caps, dict) and caps.get("status") == "ok":
        canonical_map = canonical_map or {}
        lower_model = str(canonical_model).lower()
        if provider_model_auto_hidden_by_manual_map(config, provider, canonical_model, canonical_map):
            return False
        if canonical_model in canonical_map or lower_model in canonical_map:
            return canonical_model_visible(
                config, provider, canonical_model, canonical_map, caps.get("variant_map") or {}
            )
        return False

    if "assume_supports_unknown_models" in pcfg:
        return bool(pcfg.get("assume_supports_unknown_models"))
    if manual_filter_active:
        return False
    return bool(models_cfg.get("assume_supports_unknown_models", True))


def default_models():
    return {
        "data": [
            {
                "type": "model",
                "id": "claude-sonnet-4-20250514",
                "display_name": "Claude Sonnet 4",
                "created_at": "2025-05-14T00:00:00Z",
            },
            {
                "type": "model",
                "id": "claude-3-5-sonnet-20241022",
                "display_name": "Claude 3.5 Sonnet",
                "created_at": "2024-10-22T00:00:00Z",
            },
            {
                "type": "model",
                "id": "claude-opus-4-20250514",
                "display_name": "Claude Opus 4",
                "created_at": "2025-05-14T00:00:00Z",
            },
            {
                "type": "model",
                "id": "deepseek-v4-flash",
                "display_name": "DeepSeek V4 Flash",
                "created_at": "2025-01-01T00:00:00Z",
            },
        ],
        "has_more": False,
        "first_id": "claude-sonnet-4-20250514",
        "last_id": "deepseek-v4-flash",
    }


def _provider_format_enabled(pcfg: Dict[str, Any], fmt: str) -> bool:
    entry = (pcfg.get("formats") or {}).get(fmt)
    if isinstance(entry, dict):
        return bool(entry.get("enabled"))
    return bool(entry)


def is_google_native_provider(pcfg: Dict[str, Any]) -> bool:
    """True when the provider speaks Google native generateContent.

    Discovery uses this to pick /v1beta/models + x-goog-api-key and to accept
    the native {"models": [...]} payload shape. A provider that also enables a
    standard format (e.g. an OpenAI-compat gateway that additionally fronts
    Gemini) keeps the OpenAI discovery path.
    """
    if not _provider_format_enabled(pcfg, "google_generate"):
        return False
    return not any(
        _provider_format_enabled(pcfg, fmt)
        for fmt in ("chat_completions", "responses", "anthropic_messages")
    )


def normalize_models_payload(data: Any) -> Any:
    """Translate a Google listModels body into the OpenAI {data:[...]} shape.

    ``name`` carries a ``models/`` resource prefix and ``supportedGenerationMethods``
    filters non-generate models (embeddings-only etc.) out of the catalog.
    """
    if not isinstance(data, dict) or isinstance(data.get("data"), list):
        return data
    raw_models = data.get("models")
    if not isinstance(raw_models, list):
        return data
    out = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        mid = name[len("models/"):] if name.startswith("models/") else name
        methods = item.get("supportedGenerationMethods") or []
        if methods and not any(str(method) in ("generateContent", "streamGenerateContent") for method in methods):
            continue
        entry: Dict[str, Any] = {
            "type": "model",
            "id": mid,
            "display_name": str(item.get("displayName") or mid),
        }
        description = str(item.get("description") or "")
        if description:
            entry["description"] = description
        created = str(item.get("createdAt") or "")
        if created:
            entry["created_at"] = created
        out.append(entry)
    return {"data": out, "has_more": False, "object": "list"}


def fetch_upstream_models(
    config: Dict[str, Any],
    router,
    upstream_client,
    *,
    format_provider: Optional[Callable[[str], str]] = None,
    only_provider: Optional[str] = None,
):
    models_source = str((config.get("models") or {}).get("models_source", "first_healthy_provider"))
    providers_cfg = config.get("providers") or {}
    hprov = format_provider or (lambda provider: f"provider={provider}")

    def fetch_one(provider: str, selected_key_entry: Any = None):
        pcfg = providers_cfg.get(provider) or {}
        if not pcfg.get("enabled", True):
            return None

        raw_base_url = pcfg.get("base_url") or ""
        base_url = raw_base_url if raw_base_url.endswith("/") else raw_base_url.rstrip("/")
        models_path = pcfg.get("models_path") or ("/v1beta/models" if is_google_native_provider(pcfg) else "/v1/models")
        key_entry = selected_key_entry
        if key_entry is None and hasattr(router, "first_healthy_key_entry"):
            selected = router.first_healthy_key_entry(provider)
            if selected:
                _key_index, key_entry = selected
        if key_entry is None:
            key_entry = (pcfg.get("keys") or [""])[0]
        key = key_value(key_entry)
        headers = {}
        headers.update((pcfg.get("headers") or {}))
        if is_google_native_provider(pcfg):
            headers["x-goog-api-key"] = key
            if not (pcfg.get("headers") or {}):
                headers.pop("Authorization", None)
        else:
            headers["Authorization"] = f"Bearer {key}"
        configured_ua = ""
        for header_name in list(headers.keys()):
            if str(header_name).lower() == "user-agent":
                configured_ua = configured_ua or str(headers.get(header_name) or "").strip()
                headers.pop(header_name, None)
        provider_ua = str(pcfg.get("user_agent") or "").strip()
        if provider_ua:
            headers["User-Agent"] = provider_ua
        elif client_ua := (format_provider and getattr(format_provider, "_client_ua", None)):
            headers["User-Agent"] = client_ua
        else:
            headers["User-Agent"] = configured_ua or "Mozilla/5.0"

        # 内网/单标签主机（docker 服务名等）绕过代理直连——发现路径与真实
        # 路由保持一致；详见 proxy_utils.should_bypass_proxy。
        proxy_url = resolve_upstream_proxy(base_url, key_proxy(key_entry), pcfg.get("proxy"), config.get("proxy"))

        errors: List[str] = []
        skip_origin_fallback = False

        def _fetch(candidate_base_url: str):
            nonlocal skip_origin_fallback
            try:
                data = upstream_client.fetch_models(candidate_base_url, models_path, headers=headers, timeout_s=6, proxy_url=proxy_url)
                if data:
                    return normalize_models_payload(data)
                errors.append(f"{candidate_base_url.rstrip('/')}{models_path}: empty response")
                return None
            except Exception as e:
                sanitized = _sanitize_error(e, pcfg.get("keys") or [])
                errors.append(f"{candidate_base_url.rstrip('/')}{models_path}: {sanitized}")
                if (
                    sanitized.startswith("HTTP 401 ")
                    or sanitized.startswith("HTTP 403 ")
                    or isinstance(e, (URLError, socket.timeout, TimeoutError, OSError))
                    or "URLError" in sanitized
                    or "TimeoutError" in sanitized
                    or "timed out" in sanitized.lower()
                    or "ConnectionRefused" in sanitized
                ):
                    skip_origin_fallback = True
                return None

        data = _fetch(base_url)
        if data:
            return data

        if not skip_origin_fallback:
            parsed = urlparse(base_url)
            if parsed.scheme and parsed.netloc and (parsed.path or "").strip("/"):
                origin_url = f"{parsed.scheme}://{parsed.netloc}"
                if origin_url != base_url:
                    data = _fetch(origin_url)
                    if data:
                        return data

        # static_models as fallback when live fetch fails
        static_gid = None
        if selected_key_entry is not None and (pcfg.get("key_groups") or []):
            grp = _provider_key_groups_by_key_id(pcfg).get(key_fingerprint(selected_key_entry)[:10])
            if grp:
                static_gid = grp.get("id")
        static_models = provider_static_models(config, provider, group_id=static_gid)
        if static_models:
            items = [{"id": mid, "object": "model"} for mid in static_models]
            if items:
                out = {"object": "list", "data": items, "_source": "static"}
                if errors:
                    out["_error"] = "Live /v1/models failed; using static_models fallback: " + "; ".join(errors)
                return out
        if errors:
            raise RuntimeError("; ".join(errors))
        return data

    if only_provider:
        provider = str(only_provider)
        if provider not in providers_cfg:
            raise ValueError(f"unknown provider: {provider}")
        clear_cache(provider)
        try:
            pcfg = providers_cfg.get(provider) or {}
            configured_keys = list(pcfg.get("keys") or [])
            if not configured_keys:
                configured_keys = [""]
            previous_key_caps = (
                ((config.get("models") or {}).get("provider_key_model_capabilities") or {}).get(provider) or {}
            )
            next_key_caps = {}
            provider_union: Dict[str, Dict[str, Any]] = {}
            canonical_map: Dict[str, str] = {}
            variant_map: Dict[str, List[str]] = {}
            raw_ids: List[str] = []
            errors = []
            unreachable_endpoints: Dict[Tuple[str, Optional[str]], str] = {}
            endpoint_lock = threading.Lock()
            base_url_cfg = str(pcfg.get("base_url") or "").rstrip("/")

            def _probe_key(item: Tuple[int, Any]):
                key_index, key_entry = item
                fp = key_fingerprint(key_entry)
                ep_proxy = resolve_upstream_proxy(base_url_cfg, key_proxy(key_entry), pcfg.get("proxy"), config.get("proxy"))
                ep_key = (base_url_cfg, ep_proxy)
                with endpoint_lock:
                    prior_err = unreachable_endpoints.get(ep_key)
                static_gid = None
                if pcfg.get("key_groups"):
                    grp = _provider_key_groups_by_key_id(pcfg).get(fp[:10])
                    if grp:
                        static_gid = grp.get("id")
                if prior_err is not None and not provider_static_models(config, provider, group_id=static_gid):
                    return key_index, key_entry, fp, None, RuntimeError(prior_err)
                try:
                    upstream_data = fetch_one(provider, key_entry)
                    return key_index, key_entry, fp, upstream_data, None
                except Exception as exc:
                    err_s = _sanitize_error(exc, configured_keys)
                    if (
                        "URLError" in err_s
                        or "TimeoutError" in err_s
                        or "timed out" in err_s.lower()
                        or "ConnectionRefused" in err_s
                    ):
                        with endpoint_lock:
                            unreachable_endpoints.setdefault(ep_key, err_s)
                    return key_index, key_entry, fp, None, exc

            if len(configured_keys) > 1:
                key_ex = concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(6, len(configured_keys))
                )
                try:
                    key_results = list(key_ex.map(_probe_key, enumerate(configured_keys)))
                finally:
                    key_ex.shutdown(wait=False, cancel_futures=True)
            else:
                key_results = [_probe_key(item) for item in enumerate(configured_keys)]

            for key_index, key_entry, fingerprint, upstream_data, fetch_exc in key_results:
                try:
                    if fetch_exc is not None:
                        raise fetch_exc
                    if not upstream_data:
                        raise RuntimeError("empty upstream models")
                    key_union, key_map, key_raw_ids, key_variants = parse_provider_models(provider, upstream_data)
                    if not key_raw_ids:
                        raise RuntimeError("empty upstream models")
                    fallback_error = (
                        str(upstream_data.get("_error") or "")
                        if isinstance(upstream_data, dict)
                        else ""
                    )
                    key_capability = {
                        "status": "ok",
                        "key_index": key_index,
                        "fetched_at": int(time.time()),
                        "models": list(key_raw_ids),
                        "canonical_map": dict(key_map),
                        "variant_map": {k: list(v) for k, v in key_variants.items()},
                    }
                    if fallback_error:
                        key_capability["error"] = fallback_error
                        errors.append(f"key {key_index}: {fallback_error}")
                    next_key_caps[fingerprint] = key_capability
                    for model_id, model_info in key_union.items():
                        provider_union.setdefault(model_id, model_info)
                    for model_id, raw_model in key_map.items():
                        canonical_map.setdefault(model_id, raw_model)
                    for model_id, key_raws in key_variants.items():
                        bucket = variant_map.setdefault(model_id, [])
                        for raw_model in key_raws:
                            if raw_model not in bucket:
                                bucket.append(raw_model)
                    raw_ids.extend(key_raw_ids)
                except Exception as exc:
                    error = _sanitize_error(exc, configured_keys)
                    errors.append(f"key {key_index}: {error}")
                    previous = previous_key_caps.get(fingerprint) if isinstance(previous_key_caps, dict) else None
                    if isinstance(previous, dict) and previous.get("status") in ("ok", "stale"):
                        retained = dict(previous)
                        retained["status"] = "stale"
                        retained["key_index"] = key_index
                        retained["error"] = error
                        next_key_caps[fingerprint] = retained
                        for model_id, raw_model in (retained.get("canonical_map") or {}).items():
                            canonical_map.setdefault(model_id, raw_model)
                        for model_id, retained_raws in (retained.get("variant_map") or {}).items():
                            bucket = variant_map.setdefault(model_id, [])
                            for raw_model in retained_raws:
                                if raw_model not in bucket:
                                    bucket.append(raw_model)
                        raw_ids.extend(retained.get("models") or [])
                    else:
                        next_key_caps[fingerprint] = {
                            "status": "error",
                            "key_index": key_index,
                            "fetched_at": int(time.time()),
                            "models": [],
                            "canonical_map": {},
                            "variant_map": {},
                            "error": error,
                        }
            # Publish the key-level snapshot before the empty-catalog bail-out:
            # every entry in next_key_caps is keyed by a *currently configured*
            # fingerprint, so this is also what drops orphans left behind by
            # deleted or rotated keys when every key fails at once.
            models_cfg = config.setdefault("models", {})
            models_cfg.setdefault("provider_key_model_capabilities", {})[provider] = next_key_caps
            if not raw_ids:
                raise RuntimeError("; ".join(errors) or "empty upstream models")
            # Deterministic variant order per canonical: primary (canonical_map
            # pick) first, remaining copies by (length, id).
            for canonical, raws in variant_map.items():
                primary = canonical_map.get(canonical) or ""
                ordered = [raw for raw in sorted(raws, key=lambda item: (len(item), item)) if raw != primary]
                variant_map[canonical] = ([primary] if primary else []) + ordered
            raw_ids = _dedupe([str(model) for model in raw_ids if str(model or "").strip()])
            anth = _models_payload_from_ids(raw_ids)
            _store_provider_capabilities(
                config,
                provider,
                status="ok",
                canonical_map=canonical_map,
                raw_ids=raw_ids,
                variant_map=variant_map,
                error="; ".join(errors),
            )
            with _cache_lock:
                _cached_models_by_provider[provider] = anth
            # Keep _union_model_id_set fresh for routing/aliasing (lightweight:
            # just iterates capabilities and builds a set).  The full
            # rebuild_models_union_snapshot() is deferred to the next
            # models_from_capabilities() call via the _union_dirty flag.
            _rebuild_union_model_ids_from_capabilities(config)
            print(f"[proxy] Refreshed {len(anth.get('data') or [])} models from {hprov(provider)}", flush=True)
            return anth
        except Exception as e:
            pcfg = providers_cfg.get(provider) or {}
            _store_provider_capabilities(
                config,
                provider,
                status="error",
                error=_sanitize_error(e, pcfg.get("keys") or []),
            )
            print(f"[proxy] Failed to refresh provider models ({hprov(provider)}): {e}", flush=True)
            return default_models()

    if models_source == "union":
        cache_key = "__union__"
        with _cache_lock:
            if cache_key in _cached_models_by_provider:
                return _cached_models_by_provider[cache_key]

        providers_list = [p for p in providers_cfg.keys() if (providers_cfg.get(p) or {}).get("enabled", True)]
        # A provider-level catalog is not enough when keys have different
        # entitlements. Reuse the provider refresh path, which walks every key.
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(providers_list))))
        try:
            futs = [
                ex.submit(
                    fetch_upstream_models,
                    config,
                    router,
                    upstream_client,
                    format_provider=format_provider,
                    only_provider=p,
                )
                for p in providers_list
            ]
            try:
                union_timeout = float((config.get("models") or {}).get("refresh_total_timeout_s", 8.0) or 8.0)
            except (TypeError, ValueError):
                union_timeout = 8.0
            end = time.time() + max(0.05, union_timeout)
            for fut in futs:
                remaining = max(0.0, end - time.time())
                if remaining <= 0:
                    break
                try:
                    fut.result(timeout=remaining)
                except Exception:
                    # Provider refresh stores its own sanitized error state.
                    continue
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        # Preserve the live-discovery response contract: publish discovered
        # canonical IDs only. Configured aliases are included by the separate
        # saved snapshot path, not injected into an upstream refresh response.
        discovered_ids: List[str] = []
        capabilities = ((config.get("models") or {}).get("provider_model_capabilities") or {})
        for provider in providers_list:
            capability = capabilities.get(provider) if isinstance(capabilities, dict) else None
            if not isinstance(capability, dict) or capability.get("status") != "ok":
                continue
            discovered_ids.extend(
                str(model_id)
                for model_id in (capability.get("canonical_map") or {}).keys()
                if str(model_id or "").strip()
            )
        fetched_payload = _models_payload_from_ids(discovered_ids)
        with _cache_lock:
            _cached_models_by_provider[cache_key] = fetched_payload
        _rebuild_union_model_ids_from_capabilities(config)
        print(f"[proxy] Auto-fetched union models: {len(fetched_payload.get('data') or [])}", flush=True)
        return fetched_payload if fetched_payload.get("data") else default_models()

    provider = router.first_healthy_provider()
    if not provider:
        return default_models()

    with _cache_lock:
        if provider in _cached_models_by_provider:
            return _cached_models_by_provider[provider]

    return fetch_upstream_models(
        config,
        router,
        upstream_client,
        format_provider=format_provider,
        only_provider=provider,
    )
